"""Read a ZIP from a source that cannot seek, one member after the other.

A ZIP's index, the central directory, is at its end. In front of each member's data is a
local header, which holds the name, the time, the method and often the sizes. It does
not hold what the member is: a symlink, its permissions and a comment are in the index
alone. :class:`ZipPipeReader` hands out each member as its local header arrives, reads
the index after the last one, and completes the listing from it.

**What the caller gets while the index is unread** is a :class:`PipeMember`, on which
every field the index decides raises (maintainer, 2026-12-27). A default would be a
wrong answer that most archives hide: code that publishes a symlink's target as a file's
content passes its tests until an archive with a symlink comes. A raise fails on the
first ZIP. The reader works on a member of its own, with provisional types, for as long
as the pass is at it. Then the caller's object takes its place in the listing, and once
the index has been read it becomes a plain :class:`~archivey.types.ArchiveMember` with
every field. So code that keeps the loop's members sees them completed, as on every
other format.

**The index is checked, not merged.** The members have been handed out by the time it is
read. When it names another member than the local headers did, leaves one out, lists
one twice or contradicts a name, CRC-32, size or encryption, the pass ends with
``CorruptionError``, and the listing keeps the fields unknown. The seekable reader
reads such archives by the index and reports the difference.

**Where a member's data ends** is known from its local header, or the header leaves its
size to a record after the data (bit 3), which
:class:`~archivey.internal.backends.zip.local_walk.DescriptorScan` looks for. The data
can hold a false one: content that DEFLATE stores as it is, with such a record and a
local header planted in it, would add a member to an honest archive. So:

- The scan's end counts once the member's decoder has reached its own end there, for
  which a member nobody reads is decoded too. When it has not, the pass ends with
  ``CorruptionError`` in front of the next header (:meth:`ZipPipeReader._reach_end`).
- Encrypted data passes on the scan alone: who chose the content does not know the
  stored bytes.
- A STORED member has no decoder, and its CRC-32 can be planted with the rest. Nothing
  tells a false end from a real one before the index does, and Python's ``zipfile``
  writes such members to a pipe, so they are read. The pass then ends with
  ``CorruptionError``, after the planted member was handed out.

What the seekable reader does with a second look at the data has no equivalent here: of
several passwords, the first that passes the member's quick check is used; and
:data:`_NEEDS_SIZE` lists what cannot be read when the sizes come after the data.

**A symlink's target** is in the member's data, and only the index says that the member
is a link (maintainer, 2026-12-31). So the data is looked at as it passes, only what can
be a target is kept (:class:`_LinkScan`, :meth:`ZipPipeReader._link_data`), and the
index then settles it. A Windows link holds a reparse buffer, which names its own kind
and length in its first 8 bytes, as other data does not by chance. A Unix link holds
plain text, which nothing tells from a small file: one line of up to 4096 bytes is kept,
within a bound of its own (:meth:`ZipPipeReader._keep_text`).

No member is decoded twice by a slow method for this, or decoded only for this when that
is slow or could ask for a password. A stored or deflated member is looked at whether or
not the caller reads it, as that costs little (unless isolated decoders or
``use_rapidgzip=ON`` send a deflated one to the codec layer). So is a compressed one
with its sizes after the data, which is decoded to its end anyway. Any other, and an
encrypted one, is looked at when the caller reads it.
"""

from __future__ import annotations

import dataclasses
import re
import zlib
from collections.abc import Callable, Generator, Iterator
from contextlib import closing
from dataclasses import replace
from typing import TYPE_CHECKING, Any, BinaryIO, NoReturn, cast

from archivey.config import AcceleratorMode
from archivey.cost import AccessCost, CostReceipt, ListingCost, StreamCapability
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    ResourceLimitError,
    StreamNotSeekableError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.zip.extras import (
    _UNICODE_PATH_TAG,
    _unicode_path_name,
    split_extra_fields,
)
from archivey.internal.backends.zip.local_headers import _local_crc_stands_in
from archivey.internal.backends.zip.local_walk import (
    DescriptorScan,
    LocalEntry,
    LocalHeaderWalk,
    missing_end_record_error,
)
from archivey.internal.backends.zip.members import (
    _ZipLocator,
    set_deferred_fields,
    size_may_wrap,
)
from archivey.internal.backends.zip.methods import (
    _METHOD_DEFLATE,
    _METHOD_STORED,
    _WINZIP_AES_METHOD,
    _ZIP_MASK_ENCRYPTED,
    _ZIP_MASK_LZMA_EOS_MARKER,
    _ZIP_MASK_UTF8,
    DEFLATE_GROWTH,
    RAW_DEFLATE_WBITS,
)
from archivey.internal.backends.zip.parser import (
    CENTRAL_HEADER_SIZE,
    EOCD_SEARCH_WINDOW,
    EOCD_SIZE,
    NO_END_RECORD_MSG,
    CentralDirectoryWalk,
    CentralEntry,
    EndRecord,
    LocalHeader,
    SpannedPartsError,
    locate_end_record,
    read_end_record,
    spanned_parts_missing,
)
from archivey.internal.backends.zip.passwords import (
    HeaderEncryption,
    _is_encrypted_entry,
)
from archivey.internal.backends.zip.shared_reader import ZipReaderBase
from archivey.internal.base_reader import (
    DEFAULT_FILE_COPY_PASS,
    _apply_last_entry_wins_is_current,
)
from archivey.internal.link_target_data import (
    MAX_LINK_TARGET_BYTES,
    apply_reparse_data,
    link_data_refused_by_size,
)
from archivey.internal.listing_limits import (
    archive_comment_bytes,
    member_metadata_bytes,
)
from archivey.internal.overrides import override
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.streamtools import ReadOnlyIOStream
from archivey.internal.windows_reparse import (
    REPARSE_HEADER_BYTES,
    reparse_payload_length,
    shorten_reparse_data,
)
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_SIZE_MOD_2_32,
    ArchiveFormat,
    ArchiveMember,
    MemberStreams,
    MemberType,
)

if TYPE_CHECKING:
    from archivey.config import ArchiveyConfig
    from archivey.diagnostics import ExtractionReport
    from archivey.internal.base_reader import FileCopyPass, MemberStreamParts
    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.open_site import OpenSite
    from archivey.internal.password import _PasswordCandidates
    from archivey.internal.source import ArchiveSource
    from archivey.internal.streams.archive_stream import (
        ArchiveStreamImpl,
        ExceptionTranslator,
        RewindWarning,
    )
    from archivey.types import MemberSelectorArg

_ZIP_PIPE_COST = CostReceipt(
    listing_cost=ListingCost.REQUIRES_SCANNING,  # members are found by their headers
    access_cost=AccessCost.DIRECT,  # each member's data is independent
    stream_capability=StreamCapability.FORWARD_ONLY,
    solid_block_count=None,
)
_READ_CHUNK = 1 << 16
_U32_MAX = (1 << 32) - 1
# The bytes of the shortest data descriptor with 8-byte sizes. The longest with 4-byte
# sizes has 16.
_WIDE_DESCRIPTOR = 20
_NONZERO = re.compile(rb"[^\0]")
# A compressed size larger than any member: what the decrypt stages are given when the
# size comes after the data, whose end the scan finds.
_UNKNOWN_LENGTH = 1 << 62
# Methods with no end marker of their own that archivey relies on (Shrink, Reduce,
# Implode, PPMd): only the member's size ends the decode.
_NEEDS_SIZE = frozenset({1, 2, 3, 4, 5, 6, 98})
_METHOD_LZMA = 14
_COPY_HINT = (
    "archivey.open_pipe(allow_temp_copy=True) copies the archive to a temporary file "
    "and reads it from there"
)

# --- The member a caller gets while the index is unread ---------------------------------

# The fields the index decides. ``None`` or a default would read as an answer: ``mode``
# is ``None`` for a member that records none, ``link_target`` for one that is no link.
_FROM_INDEX = (
    "type",
    "mode",
    "uid",
    "gid",
    "link_target",
    "link_target_member",
    "is_current",
    "comment",
    "create_system",
    "windows_attrs",
)
_KNOWN = tuple(
    f.name
    for f in dataclasses.fields(ArchiveMember)
    if f.name not in _FROM_INDEX and f.name != "_raw"
)


def _refuse_field(name: str) -> NoReturn:
    raise ArchiveyUsageError(
        f"member.{name} is not known while a ZIP is read from a pipe: the ZIP records it "
        "in its index, which comes after the last member. Read it when the loop has "
        "ended, or from members_report().members. To know it in the loop, open the "
        "ZIP from a file, or pass allow_temp_copy=True to open_pipe()"
    )


def _from_index(name: str) -> Any:
    def get(self: ArchiveMember) -> NoReturn:
        _refuse_field(name)

    return property(get, doc="Not known until the ZIP's index has been read.")


class PipeMember(ArchiveMember):  # pyrefly: ignore[bad-class-definition]
    """A ZIP member as its local header gives it. A field the index decides raises
    ``ArchiveyUsageError`` rather than hold a default, and so does what is worked out
    from one (``is_file``, ``is_link``).

    ``ArchiveyUsageError`` and not an ``AttributeError``, which ``hasattr()`` and
    ``getattr()`` with a default would hide. A subclass, so no other member pays for it,
    with no slots of its own, so a member can change between the two classes.
    """

    __slots__ = ()

    @classmethod
    def of(cls, member: ArchiveMember) -> PipeMember:
        """A copy of ``member`` without the fields the index decides."""
        new = object.__new__(cls)
        for name in _KNOWN:
            setattr(new, name, getattr(member, name))
        return new

    # The one answer the base class works out from ``extra``, which holds it only once
    # the index is read.
    @property
    @override
    def is_reparse_point(self) -> bool:
        _refuse_field("is_reparse_point")

    @override
    def replace(self, **kwargs: object) -> ArchiveMember:
        for name in kwargs:
            if name in _FROM_INDEX:
                _refuse_field(name)
            if name not in _KNOWN:
                raise TypeError(f"ArchiveMember has no field {name!r}")
        new = PipeMember.of(self)
        for name, value in kwargs.items():
            setattr(new, name, value)
        return new

    @override
    def __repr__(self) -> str:
        shown = ", ".join(
            f"{f.name}={getattr(self, f.name)!r}"
            for f in dataclasses.fields(self)
            if f.repr and f.name in _KNOWN
        )
        return f"ArchiveMember({shown}, unknown until the ZIP's end: {', '.join(_FROM_INDEX)})"

    @override
    def __eq__(self, other: object) -> bool:
        # A member whose type is unknown equals no member whose type is known.
        if not isinstance(other, PipeMember):
            return NotImplemented
        return all(
            getattr(self, f.name) == getattr(other, f.name)
            for f in dataclasses.fields(self)
            if f.compare and f.name in _KNOWN
        )

    __hash__ = None  # type: ignore[assignment]

    @override
    def __getstate__(self) -> tuple[dict[str, object] | None, dict[str, object]]:
        return None, {name: getattr(self, name) for name in _KNOWN}


for _name in _FROM_INDEX:
    setattr(PipeMember, _name, _from_index(_name))


# --- A member's data ----------------------------------------------------------------------

# The longest reparse buffer: its header holds the length of the rest in 16 bits.
_MAX_LINK_DATA = REPARSE_HEADER_BYTES + 0xFFFF
# These stand for data that is not kept. ``parse_reparse_data`` declines them, and none
# is text (:func:`_is_target_text`).
#: The data was seen, and is no link's.
_NO_LINK_DATA = b"\0"
#: The data was not seen whole, but its size alone rules out a reparse buffer.
_NO_BUFFER = b"\0\0"
#: The data can be a Unix link's target, and was dropped for the bound on that text
#: (:meth:`ZipPipeReader._keep_text`).
_DROPPED = b"\0\0\0"
#: Of a member whose own decompression ratio is past the limit: not known either, and
#: reported if it is a link.
_OVER_RATIO = b"\0\0\0\0"
# The share of ``ListingLimits.max_metadata_bytes`` that text which may be a Unix link's
# target takes, on top of that limit (:meth:`ZipPipeReader._keep_text`).
_TEXT_SHARE = 4


def _is_target_text(data: bytes) -> bool:
    """Whether ``data`` can be, or start, a Unix symlink's target: one line, no NUL. A
    target with a line break is legal and next to unknown, and most text files have one."""
    return len(data) <= MAX_LINK_TARGET_BYTES and not (b"\0" in data or b"\n" in data)


class _LinkScan:
    """Watches a member's content pass, and keeps it for as long as it can be a Unix
    symlink's target or the reparse buffer of a Windows link."""

    __slots__ = ("_kept", "_ruled_out", "_text", "at_end")

    def __init__(self) -> None:
        self._kept = bytearray()
        self._text = True
        self._ruled_out = False
        #: The content was read to its end without an error.
        self.at_end = False

    def feed(self, piece: bytes) -> None:
        if self._ruled_out:
            return
        kept = self._kept
        piece = piece[: _MAX_LINK_DATA + 1 - len(kept)]
        kept += piece
        if self._text:
            self._text = len(kept) <= MAX_LINK_TARGET_BYTES and _is_target_text(piece)
        if self._text or len(kept) <= REPARSE_HEADER_BYTES:
            return
        payload = reparse_payload_length(bytes(kept[:REPARSE_HEADER_BYTES]))
        if len(kept) > REPARSE_HEADER_BYTES + payload:
            self._ruled_out = True
            self._kept = bytearray()

    def result(self, header: LocalHeader) -> bytes | None:
        """The content, :data:`_NO_LINK_DATA`, or ``None`` when neither is known: the
        content was not seen to its end, or is not what ``header`` says. A stream can
        be damaged after its last byte of content, and then a read of it fails."""
        if self._ruled_out:
            return _NO_LINK_DATA
        kept = bytes(self._kept)
        if not self.at_end or len(kept) != header.file_size:
            return None
        if zlib.crc32(kept) == header.crc:
            return kept
        # WinZip AE-2 stores no CRC-32. Its decrypt stage checks the data at its end.
        if header.method == _WINZIP_AES_METHOD and header.crc == 0:
            return kept
        return None


class _EntryData:
    """The stored bytes of the member the walk is at, up to their end.

    :meth:`open` gives a stream over them. More than one can be opened while the
    member's password is being looked for, each from the start: the bytes read are kept
    until :meth:`settle_start`, and only the last stream opened may be read on.
    """

    def __init__(
        self,
        walk: LocalHeaderWalk,
        entry: LocalEntry,
        *,
        scan_links: bool,
        inflates_here: bool,
    ) -> None:
        self.entry = entry
        self._source = walk.source
        self._scan: DescriptorScan | None = walk.scan(entry) if entry.deferred else None
        self._left = 0 if entry.deferred else entry.header.compressed_size
        self._ahead = bytearray()
        self._start: bytearray | None = bytearray()
        #: The source ended inside the data.
        self.cut = False
        #: The scan's end is unproven until the member's decoder has reached its own.
        self.unproven = entry.deferred and not (
            entry.header.method == _METHOD_STORED
            or entry.header.flags & _ZIP_MASK_ENCRYPTED
        )
        #: The decoder opened last, and the error that stopped it.
        self.decoder: _LateCheck | None = None
        self.failed: KeptError | None = None
        #: How many bytes the data decoded to, once a decoder has reached its end and
        #: agreed with the descriptor.
        self.decoded_size: int | None = None
        self._passed = 0
        header = entry.header
        plain = not (
            header.flags & _ZIP_MASK_ENCRYPTED or header.method == _WINZIP_AES_METHOD
        )
        fits = header.file_size <= _MAX_LINK_DATA
        self.scans_stored = plain and header.method == _METHOD_STORED
        #: The stored bytes of a member that can be a link, when its content can be had
        #: from them at little cost (:meth:`ZipPipeReader._link_in_raw`).
        self.raw: bytearray | None = (
            bytearray()
            if scan_links
            and plain
            and not entry.deferred
            and (
                header.method == _METHOD_STORED
                or (header.method == _METHOD_DEFLATE and inflates_here)
            )
            and fits
            and header.compressed_size <= header.file_size + DEFLATE_GROWTH
            else None
        )
        #: A read of this member by the caller looks for the link's data too, so that it
        #: is not decoded twice.
        self.inflates = self.raw is not None and header.method == _METHOD_DEFLATE
        #: Looks for a link's data in any other member that can be one. Fed here when
        #: the size comes after the data and the stored bytes are the content, and else
        #: by the member's decoder. An encrypted member has one at any size: a file read
        #: settles it only once the data decrypts, which takes the right password.
        self.link_scan = (
            _LinkScan()
            if scan_links and self.raw is None and (entry.deferred or fits or not plain)
            else None
        )

    def stopped_by(self, exc: BaseException) -> None:
        """Note that ``exc`` stopped a read of the data. After an interrupt neither the
        data nor the walk reads on (:meth:`ForwardSource.stopped_by`)."""
        self._source.stopped_by(exc)

    def check_count(self) -> None:
        """Raise the refusal of an earlier read that an interrupt stopped, if any: a
        decoder can still hold bytes, and give them with no read of the source."""
        self._source.check_count()

    def open(self) -> BinaryIO:
        if self._start is None:
            raise ArchiveyUsageError("A ZIP member's data was opened twice in one pass")
        self._ahead[:0] = self._start
        self._start.clear()
        return cast("BinaryIO", _EntryStream(self))

    def settle_start(self) -> None:
        """No other stream will be opened: stop keeping what is read."""
        self._start = None

    def read(self, n: int) -> bytes:
        """Up to ``n`` bytes, fewer only at the end of the data."""
        self._source.check_count()
        while len(self._ahead) < n:
            piece = self._next(n - len(self._ahead))
            if not piece:
                break
            self._ahead += piece
        data = bytes(self._ahead[:n])
        del self._ahead[:n]
        if self._start is not None:
            self._start += data
        return data

    def _next(self, n: int) -> bytes:
        try:
            if self._scan is not None:
                piece = self._scan.next_piece()
                self._passed += len(piece)
                if self.scans_stored and self.link_scan is not None:
                    self.link_scan.feed(piece)
                    self.link_scan.at_end = not piece
                return piece
            piece = self._source.read(min(n, self._left))
            self._left -= len(piece)
            if not piece and self._left:
                raise TruncatedError(
                    f"ZIP stream ends inside member #{self.entry.index}'s data "
                    f"({self._left} bytes short)"
                )
            if self.raw is not None:
                self.raw += piece
            return piece
        except TruncatedError:
            self.cut = True
            raise

    def stored_size(self) -> tuple[int, bool]:
        """The stored bytes read so far, and whether they are all of them."""
        return self._passed, self._scan is None or self._scan.descriptor is not None

    def release(self) -> None:
        """Close the decoder kept to prove the end, if there is one."""
        if self.decoder is not None:
            self.decoder.close()

    def finish(self) -> LocalHeader:
        """Move past the rest of the data. Returns the member's header, with the CRC-32
        and sizes from its data descriptor when they come after the data."""
        self._source.check_count()
        self._ahead.clear()
        self._start = None
        while self._next(_READ_CHUNK):
            pass
        header = self.entry.header
        if self._scan is None:
            return header
        descriptor = self._scan.descriptor
        assert descriptor is not None
        return replace(
            header,
            crc=descriptor.crc,
            compressed_size=descriptor.compressed_size,
            file_size=(
                descriptor.file_size if self.decoded_size is None else self.decoded_size
            ),
        )

    @property
    def low_size_only(self) -> bool:
        """After :meth:`finish`: its ``file_size`` is the size modulo 2**32, because the
        descriptor has 4-byte sizes and nothing measured the data."""
        descriptor = None if self._scan is None else self._scan.descriptor
        return (
            descriptor is not None
            and self.decoded_size is None
            and descriptor.length < _WIDE_DESCRIPTOR
            # A STORED member's is the measured one, in full.
            and (
                self.entry.header.method != _METHOD_STORED
                or bool(self.entry.header.flags & _ZIP_MASK_ENCRYPTED)
            )
        )

    @property
    def may_wrap(self) -> bool:
        """After :meth:`finish`: its ``file_size`` was measured and its descriptor has
        4-byte sizes, so the index may hold the low 32 bits (:func:`_sizes_agree` says
        for which writer)."""
        descriptor = None if self._scan is None else self._scan.descriptor
        return (
            descriptor is not None
            and descriptor.length < _WIDE_DESCRIPTOR
            and not self.low_size_only
        )


@dataclasses.dataclass(slots=True)
class _ReadMember:
    """What the index is checked against, for each member read. Not the local header:
    its extra field would stay in memory, outside ``ListingLimits``."""

    member: ArchiveMember
    name: bytes
    data_start: int
    method: int
    flags: int
    crc: int
    compressed_size: int
    file_size: int
    #: ``file_size`` is the size modulo 2**32.
    low_size_only: bool
    #: The index may hold ``file_size`` modulo 2**32 (:func:`_sizes_agree`).
    may_wrap: bool
    encryption: HeaderEncryption
    #: What the member's data holds if the index says that it is a link: text, a
    #: reparse buffer, shortened, :data:`_NO_LINK_DATA`, :data:`_NO_BUFFER`,
    #: :data:`_DROPPED` or :data:`_OVER_RATIO`. ``None``: not known.
    link_data: bytes | None
    #: How long the stored data was, which the descriptor may state wrongly.
    stored_size: int
    #: What the member was charged to ``max_metadata_bytes`` as it was listed.
    charged: int


class _EntryStream(ReadOnlyIOStream):
    """A stream over an :class:`_EntryData`. Closing it leaves the data to the walk."""

    def __init__(self, data: _EntryData) -> None:
        super().__init__()
        self._data = data

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        try:
            if n is not None and n >= 0:
                return self._data.read(n)
            parts = []
            while piece := self._data.read(_READ_CHUNK):
                parts.append(piece)
            return b"".join(parts)
        except BaseException as exc:
            self._data.stopped_by(exc)
            raise


class _LateCheck(ReadOnlyIOStream):
    """Decoded data whose CRC-32 and size come after it, checked by the read that finds
    the end. Owns ``decoded``."""

    def __init__(self, decoded: BinaryIO, data: _EntryData) -> None:
        # Before anything that can raise, so close() can read it.
        self._decoded = decoded
        self._data = data
        super().__init__()
        data.decoder = self
        self._link_scan: _LinkScan | None = None
        if data.link_scan is not None and not data.scans_stored:
            # Its own, as a password that does not fit decodes to other bytes.
            self._link_scan = data.link_scan = _LinkScan()
        self._crc = 0
        #: The decoded bytes read so far.
        self.size = 0
        self._failed: KeptError | None = None

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if self._failed is not None:
            self._failed.raise_again()
        self._data.check_count()
        if n is None:
            n = -1
        try:
            try:
                data = self._decoded.read(n)
            except Exception as exc:
                self._data.failed = KeptError.of(exc)
                raise
            self._crc = zlib.crc32(data, self._crc)
            self.size += len(data)
            if self._link_scan is not None:
                self._link_scan.feed(data)
            if n < 0 or (n and not data):
                self._data.unproven = False
                self._check()
                if self._link_scan is not None:
                    self._link_scan.at_end = True
            return data
        except BaseException as exc:
            # An interrupt between the decoder and the two counts here would make the
            # check at the end report sound data as damaged.
            self._data.stopped_by(exc)
            raise

    def _check(self) -> None:
        header = self._data.finish()
        size = self.size & _U32_MAX if self._data.low_size_only else self.size
        if header.crc == self._crc and header.file_size == size:
            self._data.decoded_size = self.size
            return
        error: ArchiveyError
        if self.size < header.file_size and (
            # A 4-byte descriptor has the size modulo 2**32, which says nothing of data
            # past 4 GiB.
            self.size <= _U32_MAX or not self._data.low_size_only
        ):
            # As from a file.
            error = TruncatedError(
                f"Decompressed content ended after {self.size} of {header.file_size} "
                "expected bytes."
            )
        else:
            error = CorruptionError(
                f"ZIP member's data has CRC-32 {self._crc:08x} and {self.size} bytes, "
                f"and the data descriptor after it says {header.crc:08x} and "
                f"{header.file_size}"
            )
        self._failed = KeptError.of(error)
        raise error

    @override
    def close(self) -> None:
        if not self.closed:
            try:
                self._decoded.close()
            finally:
                super().close()


class _Inflating(ReadOnlyIOStream):
    """The content of a deflated member from all of its stored bytes, decoded no
    further than it is read."""

    def __init__(self, raw: bytearray) -> None:
        super().__init__()
        self._decoder = zlib.decompressobj(RAW_DEFLATE_WBITS)
        self._left: bytes | bytearray = raw

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if n == 0 or self._decoder.eof:
            return b""
        data = self._decoder.decompress(self._left, max(n or 0, 0))
        self._left = self._decoder.unconsumed_tail
        return data

    @property
    def ended_with_its_data(self) -> bool:
        """Whether the deflate stream ended where the stored bytes do."""
        decoder = self._decoder
        return decoder.eof and not (decoder.unused_data or decoder.unconsumed_tail)


class _Scanned(ReadOnlyIOStream):
    """The decoded data of a member with its sizes in front, shown to a
    :class:`_LinkScan` as the caller reads it. Owns ``decoded``."""

    def __init__(self, decoded: BinaryIO, data: _EntryData) -> None:
        # Before anything that can raise, so close() can read it.
        self._decoded = decoded
        super().__init__()
        self._data = data
        # Its own, as a password that does not fit decodes to other bytes.
        self._scan = data.link_scan = _LinkScan()

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        self._data.check_count()
        try:
            data = self._decoded.read(n)
            self._scan.feed(data)
            if n is None or n < 0 or (n and not data):
                self._scan.at_end = True
            return data
        except BaseException as exc:
            # An interrupt after the decoder's read would lose what it gave.
            self._data.stopped_by(exc)
            raise

    @override
    def close(self) -> None:
        if not self.closed:
            try:
                self._decoded.close()
            finally:
                super().close()


class _Lent(ReadOnlyIOStream):
    """A member's :class:`_LateCheck` as the caller's stream reads it. Closing it leaves
    the decoder to the pass, which reads on to prove the end
    (:meth:`ZipPipeReader._reach_end`) and closes it (:meth:`_EntryData.release`)."""

    def __init__(self, decoder: _LateCheck) -> None:
        super().__init__()
        self._decoder = decoder

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        return self._decoder.read(n)


def _sizes_agree(entry: CentralEntry, read: _ReadMember, *, zip64: bool) -> bool:
    """Whether the index's ``entry`` gives the uncompressed size ``read`` has.

    A size a header or a descriptor merely states must be the same number. macOS
    Archive Utility writes the low 32 bits of a size past 4 GiB in the index as well as
    in the descriptor, and the seekable reader works out the real size for the entries
    of that writer alone (:func:`size_may_wrap`). So the low bits are enough for those,
    when the pass measured the data."""
    if entry.file_size == read.file_size:
        return True
    if read.low_size_only:
        return entry.file_size & _U32_MAX == read.file_size
    return (
        read.may_wrap
        and entry.file_size == read.file_size & _U32_MAX
        and size_may_wrap(entry, zip64=zip64)
    )


# --- The reader -----------------------------------------------------------------------------


class ZipPipeReader(ZipReaderBase):
    """The one pass over a ZIP from a source that cannot seek."""

    _MEMBER_LIST_UPFRONT = False
    _REREADS_DATA = False

    def __init__(
        self,
        source: ArchiveSource,
        streaming: bool,
        passwords: _PasswordCandidates | None,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
        start_offset: int = 0,
    ) -> None:
        super().__init__(
            source,
            streaming,
            passwords,
            encoding,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
        self._walker = LocalHeaderWalk(cast("BinaryIO", source))
        self._current: _EntryData | None = None
        # Each member read, by its header's offset; dropped once the index has been
        # checked against them.
        self._read: dict[int, _ReadMember] = {}
        self._end_found: EndRecord | None = None
        # The bytes after the members, from ``_tail_at``.
        self._tail = bytearray()
        self._tail_at = 0
        # The index has been read and every listed member completed from it.
        self._settled = False
        # What each member the index calls a link holds, by its header's offset.
        self._link_buffers: dict[int, bytes] = {}
        # The bytes of text kept in ``_read``, and the longest text still kept.
        self._text_bytes = 0
        self._text_longest = MAX_LINK_TARGET_BYTES
        # The caller's own copy of the member the pass is at.
        self._handed: PipeMember | None = None
        # This pass hands members to the caller, not to a method of the reader.
        self._to_caller = False
        try:
            if self._walker.source.skip(start_offset) < start_offset:
                raise TruncatedError(
                    "ZIP stream ends inside the program in front of the archive"
                )
            self._first = self._walker.next_entry()
        except ArchiveyError as exc:
            self._stamp_error_context(exc)
            raise

    # -- the walk ----------------------------------------------------------------------

    @override
    def _iter_members(self) -> Iterator[ArchiveMember]:
        decoders = self._member_decoder_config
        inflates_here = (
            # A caller that asked for rapidgzip by name gets it, or the error that says
            # it is missing (DR-11): only the codec layer selects it.
            decoders.use_rapidgzip is not AcceleratorMode.ON
            # The codec layer decodes in a child process.
            and not decoders.natives.isolated
        )
        entry = self._first
        while entry is not None:
            member = self._members.from_local(entry, entry.index)
            data = self._current = _EntryData(
                self._walker,
                entry,
                scan_links=self._config.read_link_targets,
                inflates_here=inflates_here,
            )
            try:
                yield member
                with self._translated_errors(member.name):
                    if data.unproven:
                        self._reach_end(member, data)
                    header = data.finish()
                    link_data = self._link_data(member, data, header)
            finally:
                data.release()
            self._current = None
            if header.name != member.raw_name:  # a Unicode Path field gave another
                self._listing_tracker.charge_walk(
                    len(header.name), "a ZIP member's name in its local header"
                )
            read = self._read[entry.offset] = _ReadMember(
                member,
                header.name,
                header.data_start,
                header.method,
                header.flags,
                header.crc,
                header.compressed_size,
                header.file_size,
                data.low_size_only,
                data.may_wrap,
                HeaderEncryption.of(header),
                link_data,
                data.stored_size()[0] if entry.deferred else header.compressed_size,
                member_metadata_bytes(member),
            )
            if entry.deferred:
                set_deferred_fields(
                    member, header.crc, header.compressed_size, header.file_size
                )
            handed, self._handed = self._handed, None
            if handed is not None:
                # The caller's object is the listed one from here on. It holds what the
                # read proved, and gets what came after the data.
                assert self._listed[-1] is member
                self._listed[-1] = handed
                read.member = handed
                handed.size = member.size
                handed.compressed_size = member.compressed_size
                handed.hashes = member.hashes
                handed.compression = member.compression
            entry = self._walker.next_entry()
        self._read_index()

    def _reach_end(self, member: ArchiveMember, data: _EntryData) -> None:
        """Decode the rest of ``member``, so that where the scan ended its data is where
        its decoder ends too. Raises when it is not, or when that cannot be told: the
        next header may then be part of this member's data."""
        try:
            if data.decoder is None:
                self._check_member_method(member)
                self._open_data(member)
                # Nobody else opens this member, so nothing it reads is kept.
                data.settle_start()
            decoder = data.decoder
            assert decoder is not None
            if data.failed is None:
                # Held to the limits as a caller's read is, from where that one stopped.
                rest = self._track_decompressed(cast("BinaryIO", decoder))
                rest = self._ratio_checked(member, rest, at=decoder.size)
                while rest.read(_READ_CHUNK):
                    pass
        except CorruptionError:
            pass  # at open, or the check of a member that ended where it should
        except Exception:
            if data.unproven and data.failed is None:
                raise  # a limit, or a method that does not decode here
        if data.unproven:
            failed = data.failed
            if (
                failed is not None
                and isinstance(failed.error, ArchiveyError)
                and not isinstance(failed.error, CorruptionError)
            ):
                failed.raise_again()  # the same, found while decoding
            data.finish()  # a stream that ends inside the data is truncated instead
            raise CorruptionError(
                f"The data of ZIP member {quoted(member.name)} does not decode to an end, "
                "and its size comes after it, so where the next member starts is not "
                f"known. {_COPY_HINT}, by its index"
            )

    def _ratio_checked(
        self, member: ArchiveMember, stream: BinaryIO, *, at: int
    ) -> BinaryIO:
        """``stream``, which has given ``at`` bytes of ``member``, held to the
        decompression ratio as a caller's read is."""
        check = self._member_ratio_check(member, counted_as=member)
        if check is None:
            return stream
        check.attach(stream, at=at)
        return cast("BinaryIO", check)

    def _link_data(
        self, member: ArchiveMember, data: _EntryData, header: LocalHeader
    ) -> bytes | None:
        """:attr:`_ReadMember.link_data` of the member the pass has gone past."""
        if not self._config.read_link_targets or data.entry.damaged_signature:
            return None  # a read of the latter is refused
        found = None
        scan = data.link_scan
        if scan is not None and (data.raw is None or scan.at_end):
            found = scan.result(header)
        elif data.raw is not None:
            found = self._link_in_raw(member, header, data.raw)
        if found is None:
            # Not seen whole, or damaged. The size alone rules out a reparse buffer, but
            # as in a file read, not for short data that was seen and failed its check.
            size = header.file_size
            seen = data.raw is not None if scan is None else scan.at_end
            other = size > _MAX_LINK_DATA or (
                0 < size <= REPARSE_HEADER_BYTES and not seen
            )
            encrypted = header.flags & _ZIP_MASK_ENCRYPTED
            return _NO_BUFFER if other and not encrypted else None
        if found is _OVER_RATIO:
            return found
        if _is_target_text(found):
            return self._keep_text(found)
        found = shorten_reparse_data(found, MAX_LINK_TARGET_BYTES)
        if len(found) == 1:
            return _NO_LINK_DATA
        self._listing_tracker.charge_walk(
            len(found), "the data of a ZIP member that can be a Windows link"
        )
        return found

    def _keep_text(self, text: bytes) -> bytes:
        """``text``, to keep until the index says whether it is a Unix link's target, or
        :data:`_DROPPED`.

        Not charged to the listing's budget, as most of it is the content of files: an
        archive of many small ones would be refused for it. It has a bound of its own
        instead, a share of the same limit. Past that the longest go, as most targets
        are short: at the default limits every one of up to 64 bytes stays. A link that
        loses its target to this is refused (:meth:`_refuse_dropped_target`)."""
        if len(text) > self._text_longest:
            return _DROPPED
        self._text_bytes += len(text)
        limit = self._config.listing_limits.max_metadata_bytes
        if limit is None:
            return text
        while self._text_bytes > limit // _TEXT_SHARE:
            longest = self._text_longest = self._text_longest // 2
            # Counted apart: this member joins ``_read`` when its data is settled.
            self._text_bytes = len(text) if len(text) <= longest else 0
            for read in self._read.values():
                kept = read.link_data
                if kept is None or not _is_target_text(kept):
                    continue
                if len(kept) > longest:
                    read.link_data = _DROPPED
                else:
                    self._text_bytes += len(kept)
        return text if len(text) <= self._text_longest else _DROPPED

    def _refuse_dropped_target(self, member: ArchiveMember) -> None:
        """Raise for a Unix link whose target :meth:`_keep_text` dropped. Only a large
        archive gets here, so a link that quietly had no target would be met in
        production and not in a test (maintainer, 2027-01-01)."""
        limit = self._config.listing_limits.max_metadata_bytes
        assert limit is not None
        raise ResourceLimitError(
            f"The target of symlink {quoted(member.name)} was not kept: in a ZIP read "
            "from a pipe, the text of small files, any of which may be a symlink's "
            f"target, is kept up to {limit // _TEXT_SHARE} bytes, a quarter of "
            f"ListingLimits.max_metadata_bytes={limit}. Raise that limit, or set "
            f"ArchiveyConfig(read_link_targets=False). {_COPY_HINT}"
        )

    def _link_in_raw(
        self, member: ArchiveMember, header: LocalHeader, raw: bytearray
    ) -> bytes | None:
        """The content of a stored or deflated member that can be a link, from its stored
        bytes. The first few rule most out, with no more of the member decoded."""
        try:
            self._check_member_method(member)
        except UnsupportedFeatureError:
            return None  # the caller's config excludes the method
        size = header.file_size
        if header.method == _METHOD_STORED:
            # Not drawn from the decode limits, here or where the scan is fed stored
            # bytes (``_EntryData._next``): they are not decoded, the pass draws nothing
            # for a skipped stored member, and ``max_metadata_bytes`` holds what is
            # kept.
            content = bytes(raw)
            if not self._may_be_link(size, content[:REPARSE_HEADER_BYTES]):
                return _NO_LINK_DATA
        else:
            inflating = _Inflating(raw)
            # Drawn from the decode limits, like any other decode of a member's data.
            stream = self._track_decompressed(cast("BinaryIO", inflating))
            try:
                content = stream.read(REPARSE_HEADER_BYTES)
                if not self._may_be_link(size, content[:REPARSE_HEADER_BYTES]):
                    return _NO_LINK_DATA
                stream = self._ratio_checked(member, stream, at=len(content))
                while len(content) <= size and (
                    piece := stream.read(size + 1 - len(content))
                ):
                    content += piece
            except zlib.error:
                return None
            except ResourceLimitError as exc:
                from archivey.internal.bomb_tracker import AlwaysStopResourceLimitError

                if isinstance(exc, AlwaysStopResourceLimitError):
                    raise
                # It fails this member only, and the pass can go on, as it can after a
                # caller's read that is refused.
                return _OVER_RATIO
            if not inflating.ended_with_its_data:
                return None
        if len(content) != size or zlib.crc32(content) != header.crc:
            return None
        return content

    @staticmethod
    def _may_be_link(size: int, head: bytes) -> bool:
        """Whether ``size`` bytes that start with ``head`` can be a reparse buffer or a
        Unix link's target."""
        return size <= REPARSE_HEADER_BYTES + reparse_payload_length(head) or (
            size <= MAX_LINK_TARGET_BYTES and _is_target_text(head)
        )

    # -- the index ---------------------------------------------------------------------

    def _read_index(self) -> None:
        """Read the index, check it against the members handed out, and complete the
        listed members from it."""
        self._hold_tail()
        size = self._tail_at + len(self._tail)
        found, stopped = locate_end_record(
            self._read_at, size, members_end=lambda: self._tail_at
        )
        if found is None:
            raise missing_end_record_error(
                self._read_at,
                self._tail_at,
                self._walker.where(),
                self._tail_at if stopped is None else stopped,
                file_size=size,
            ) or CorruptionError(NO_END_RECORD_MSG)
        try:
            self._end = self._end_found = read_end_record(self._read_at, size, found)
        except SpannedPartsError as exc:
            raise spanned_parts_missing(exc) from None
        self._refuse_declared_count_over_limit()
        # The walk's start asked for it before the end record was there.
        self._listing_tracker.account_retained_bytes(
            archive_comment_bytes(self._archive_comment())
        )
        self._report_zip64_damage()
        self._report_other_end_record()
        self._report_end_record_conflicts(self._read_at)
        walk = self._directory_walk()
        # Each member handed out gets exactly one entry. By offset and not by count: an
        # index that lists one member twice may leave another out.
        placed: dict[int, tuple[ArchiveMember, CentralEntry]] = {}
        for entry in walk:  # the tail's bound holds these too
            member = self._matching(entry)
            if entry.header_offset in placed:
                raise CorruptionError(
                    f"The ZIP's index lists the member at offset {entry.header_offset}, "
                    f"{quoted(member.name)}, twice. {_COPY_HINT}, by its index"
                )
            placed[entry.header_offset] = member, entry
        left_out = next(
            (
                read.member
                for offset, read in self._read.items()
                if offset not in placed
            ),
            None,
        )
        if left_out is not None:
            raise CorruptionError(
                f"The ZIP's index leaves out {quoted(left_out.name)}, which was read from the "
                f"archive before the index arrived. {_COPY_HINT}, by its index"
            )
        # Charged in full before any member changes, so an index over the limit leaves
        # them all as the caller had them, as one that contradicts a member does.
        completed = []
        for member, entry in placed.values():
            read = self._read[entry.header_offset]
            fresh = self._members.from_entry(
                entry,
                member.member_id,
                zip64=self._end.zip64,
                local_crc_for=self._local_crc_for,
            )
            if read.link_data == _DROPPED and fresh.type is MemberType.SYMLINK:
                raw = fresh._raw
                assert isinstance(raw, _ZipLocator)
                if raw.reparse_fallback is None:  # text is no Windows link's data
                    self._refuse_dropped_target(fresh)
            # The member keeps what the index says, and not what its local header did.
            self._listing_tracker.account_retained_bytes(
                member_metadata_bytes(fresh) - read.charged
            )
            completed.append((member, fresh, read))
        for member, fresh, read in completed:
            self._complete(member, fresh, read)
        # The index's order decides which copy of a name is current; the listing keeps
        # the order of the data.
        _apply_last_entry_wins_is_current([member for member, _ in placed.values()])
        self._report_duplicates()
        for finding in walk.findings:
            self._emit_walk_finding(finding)
        end = self._end
        archive_end = end.eocd_offset + EOCD_SIZE + end.comment_declared - self._tail_at
        if junk := _NONZERO.search(self._tail, archive_end):
            self._emit_trailing_data(junk.start() - archive_end)
        self._settled = True
        self._read = {}
        self._tail = bytearray()

    def _hold_tail(self) -> None:
        """Read everything after the members into memory, up to the most an index within
        the listing limits takes, with room for the end records and their comment. With
        no
        limit on the members, an index of the members that were read."""
        limits = self._config.listing_limits
        most, within = None, ""
        if limits.max_metadata_bytes is not None:
            entries = limits.max_members
            if entries is None:
                entries = len(self._read)
                within = (
                    f"for the {entries} members that were read, within ListingLimits."
                )
            else:
                within = f"within ListingLimits.max_members={entries} and "
            most = (
                entries * CENTRAL_HEADER_SIZE
                + limits.max_metadata_bytes
                + 4 * EOCD_SEARCH_WINDOW
            )
        source = self._walker.source
        self._tail_at = source.offset
        tail = self._tail
        while piece := source.read(_READ_CHUNK):
            tail += piece
            if most is not None and len(tail) > most:
                raise ResourceLimitError(
                    f"More than {most} bytes follow the ZIP's last member, which is more "
                    f"than an index {within}max_metadata_bytes="
                    f"{limits.max_metadata_bytes} takes"
                )

    def _read_at(self, offset: int, n: int) -> bytes:
        """The bytes after the members, by their offset in the stream. The ones before
        are gone, and read as zeros, which hold no ZIP record."""
        at = offset - self._tail_at
        if at >= 0:
            return bytes(memoryview(self._tail)[at : at + n])
        gone = min(-at, n)
        return bytes(gone) + bytes(memoryview(self._tail)[: n - gone])

    def _directory_walk(self) -> CentralDirectoryWalk:
        read = self._read

        def name_at(offset: int) -> bytes | None:
            found = read.get(offset)
            return None if found is None else found.name

        def data_start_at(offset: int) -> int | None:
            found = read.get(offset)
            return None if found is None else found.data_start

        return CentralDirectoryWalk(
            self._read_at,
            self._end,
            local_name_at=name_at,
            local_data_start_at=data_start_at,
            stored_header_at=self._stored_header_at,
        )

    def _matching(self, entry: CentralEntry) -> ArchiveMember:
        """The member handed out for the index's ``entry``, once they agree."""
        local = self._read.get(entry.header_offset)
        if local is None:
            raise CorruptionError(
                f"The ZIP's index places {self._entry_name(entry)} at offset "
                f"{entry.header_offset}, where no member was read. {_COPY_HINT}, by its "
                "index"
            )
        member = local.member
        # The bytes the listing takes the name from. A Unicode Path field in the index
        # alone would rename a member the caller has had.
        name = entry.name
        if _UNICODE_PATH_TAG in entry.extra and not entry.flags & _ZIP_MASK_UTF8:
            fields = split_extra_fields(entry.extra)
            name = _unicode_path_name(fields, name).name or name
        differ = [
            what
            for what, same in (
                ("name", local.name == entry.name and member.raw_name == name),
                ("method", local.method == entry.method),
                (
                    "encryption",
                    not local.encryption.differs_from(HeaderEncryption.of(entry)),
                ),
                (
                    "CRC-32",
                    local.crc == entry.crc
                    or _local_crc_stands_in(entry, local.flags, local.crc),
                ),
                ("size", _sizes_agree(entry, local, zip64=self._end.zip64)),
                # The walk has put back what a wrapped one lost
                # (``CentralDirectoryWalk``).
                (
                    "compressed size",
                    entry.compressed_size == local.compressed_size == local.stored_size,
                ),
            )
            if not same
        ]
        if differ:
            raise CorruptionError(
                f"The ZIP's index gives {quoted(member.name)} another {' and '.join(differ)} "
                f"than it was read with. {_COPY_HINT}, by its index"
            )
        return member

    def _entry_name(self, entry: CentralEntry) -> str:
        return repr(entry.name.decode("utf-8", "backslashreplace"))

    def _local_crc_for(self, entry: CentralEntry) -> int | None:
        local = self._read[entry.header_offset]
        return (
            local.crc if _local_crc_stands_in(entry, local.flags, local.crc) else None
        )

    def _complete(
        self, member: ArchiveMember, fresh: ArchiveMember, read: _ReadMember
    ) -> None:
        """Give the listed ``member`` everything of ``fresh``, which the seekable reader
        makes from its index entry. In place: the listing holds it, and the caller may."""
        member.__class__ = ArchiveMember
        for f in dataclasses.fields(ArchiveMember):
            if f.name[0] != "_":
                setattr(member, f.name, getattr(fresh, f.name))
        member._raw = fresh._raw
        member._size_unread = fresh._size_unread
        member._diagnostics += fresh._diagnostics
        member.compressed_size = read.compressed_size
        if not read.low_size_only:
            # The index may hold the size modulo 2**32 (:func:`_sizes_agree`).
            member.size = read.file_size
            member._size_unread = False
            member.extra.pop(EXTRA_SIZE_MOD_2_32, None)
        # A reparse point with no data is settled by ``from_entry``: it has no target.
        member._link_target_resolved = fresh._link_target_resolved
        member._link_target_absent = fresh._link_target_absent
        member._link_target_unread = (
            member.type is MemberType.SYMLINK and not fresh._link_target_resolved
        )
        loc = member._raw
        assert isinstance(loc, _ZipLocator)
        if member.type is MemberType.SYMLINK and read.link_data is not None:
            self._link_buffers[loc.header_offset] = read.link_data

    @override
    def _earlier_same_name(self, member: ArchiveMember) -> ArchiveMember | None:
        # What a duplicate is reported by, the two types, comes with the index
        # (``_report_duplicates``).
        return None

    def _report_duplicates(self) -> None:
        seen: dict[str, ArchiveMember] = {}
        for member in self._listed:
            key = member.name.removesuffix("/")
            earlier = seen.get(key)
            if earlier is not None and not (earlier.is_dir and member.is_dir):
                self._emit_presentation_shapes(member, earlier, False)
            seen[key] = member

    @override
    def _finalize_links(
        self, *, error: ArchiveyError | None, child_scope: bool
    ) -> None:
        """Resolve the links whose target the pass has kept. The others stay unread, as
        with ``read_link_targets=False``."""
        if not self._settled:
            return  # which members are links is not known
        # The names came from the local headers, and the members were the pass's own.
        self._reindex_names()
        super()._finalize_links(error=error, child_scope=child_scope)
        self._link_buffers = {}

    @override
    def _ensure_link_target(self, member: ArchiveMember) -> None:
        loc = member._raw
        assert isinstance(loc, _ZipLocator)
        if loc.strong_encryption:
            self._report_encrypted_target(member)
            return
        # A link whose data was not seen gets no report, like one under
        # ``read_link_targets=False``: nobody looked. Its being marked as looked at has
        # no effect: nothing reads a member's data once the pass has gone past it.
        data = self._link_buffers.get(loc.header_offset)
        if loc.reparse_fallback is None and member.type is not MemberType.SYMLINK:
            return
        if data == _OVER_RATIO:
            self._reports.link_target_unavailable(
                member,
                reason="target_over_ratio_limit",
                message=(
                    f"The symlink target of {quoted(member.name)} was not read: its data "
                    "is past the limit DecoderLimits.max_ratio. Leaving link_target "
                    "unset."
                ),
                target_in_archive=True,
            )
        elif loc.reparse_fallback is None:
            if link_data_refused_by_size(member, is_reparse_point=False):
                self._reports.link_target_too_long(member)
            elif data is not None and _is_target_text(data):
                member.link_target = data.decode("utf-8", errors="surrogateescape")
            elif data is not None and data != _NO_BUFFER:
                self._reports.link_target_unavailable(
                    member,
                    reason="target_not_kept",
                    message=(
                        f"The symlink target of {quoted(member.name)} was not kept while "
                        "the ZIP was read from a pipe: it is not one line of text. "
                        f"{_COPY_HINT}. Leaving link_target unset."
                    ),
                    target_in_archive=True,
                )
        elif data is not None:
            apply_reparse_data(
                self._reports, member, data, fallback_type=loc.reparse_fallback
            )

    @override
    def _mark_superseded(self) -> None:
        if self._settled:
            super()._mark_superseded()
            return
        # The index did not arrive, or contradicts what was read. What it decides stays
        # unknown, on the members the caller was not given too.
        for member in self._listed:
            member.__class__ = PipeMember

    # -- what the caller gets ----------------------------------------------------------

    def _hand_out(self, member: ArchiveMember) -> PipeMember:
        handed = self._handed = PipeMember.of(member)
        return handed

    @override
    def _stream_members(
        self,
        members: MemberSelectorArg,
        copies: FileCopyPass,
        *,
        hold_to_ratio: bool = False,
        parent: Any = None,
    ) -> Any:
        # Only ``verify_all()`` runs a pass under one of its own; it reads the data by
        # the reader's members and hands none of them out before the index is read.
        self._to_caller = parent is None
        return super()._stream_members(
            members, copies, hold_to_ratio=hold_to_ratio, parent=parent
        )

    @override
    def _iter_with_data(
        self, copies: FileCopyPass = DEFAULT_FILE_COPY_PASS
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        # Closed with this one, and not when the collector finds it (PyPy).
        with closing(cast("Generator[Any]", super()._iter_with_data(copies))) as pairs:
            for member, stream in pairs:
                yield (self._hand_out(member) if self._to_caller else member), stream

    @override
    def _pass_member_stream(
        self,
        member: ArchiveMember,
        open_member: Callable[[ArchiveMember], MemberStreamParts] | None = None,
    ) -> ArchiveStreamImpl:
        # Not the stream that reads a small member in one step: a pipe never takes that
        # step, and that stream records what it checked on ``member``, not on the
        # caller's ``PipeMember``.
        return self._lazy_member_stream(member, open_member, register=False)

    @override
    def _iter_pass(self) -> Generator[ArchiveMember, None, None]:
        with closing(super()._iter_pass()) as members:
            for member in members:
                yield self._hand_out(member)

    @override
    def extract_all(self, *args: Any, **kwargs: Any) -> ExtractionReport:
        raise StreamNotSeekableError(
            "extract_all() cannot extract a ZIP from a pipe: which members are links, and "
            f"their permissions, are in the index at the ZIP's end. {_COPY_HINT}",
            source_format=ArchiveFormat.ZIP,
            archive_name=self._archive_name,
        )

    # -- a member's data ---------------------------------------------------------------

    @override
    def _raw_member_stream(self, loc: _ZipLocator, member: ArchiveMember) -> BinaryIO:
        data = self._current
        if data is None or data.entry.offset != loc.header_offset:
            raise ArchiveyUsageError("The pass has moved past this ZIP member's data")
        return data.open()

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        if self._current is not None and self._current.entry.damaged_signature:
            raise CorruptionError("Bad magic number for file header")
        parts = self._open_data(member)
        if self._current is not None:
            self._current.settle_start()
        return parts

    def _open_data(self, member: ArchiveMember) -> MemberStreamParts:
        loc = member._raw
        assert isinstance(loc, _ZipLocator), "ZIP member is missing its locator"
        self._refuse_undecodable(loc, member)
        loc = self._to_where_it_ends(loc, member)
        if _is_encrypted_entry(loc.flags, loc.method):
            return self._open_encrypted_member(loc, member)
        return self._open_codec_member(loc, member)

    def _to_where_it_ends(self, loc: _ZipLocator, member: ArchiveMember) -> _ZipLocator:
        """``loc``, from the local header. With the sizes still to come, a copy whose data
        has no stated end: the decrypt stages read to where the data ends. Refuses a
        method that needs the size."""
        data = self._current
        if data is None or not data.entry.deferred:
            return loc
        method = loc.method if loc.aes is None else loc.aes.actual_method
        if (
            method in _NEEDS_SIZE
            or loc.method == _WINZIP_AES_METHOD
            or (method == _METHOD_LZMA and not loc.flags & _ZIP_MASK_LZMA_EOS_MARKER)
        ):
            what = "WinZip AES" if loc.aes is not None else f"method {method}"
            raise UnsupportedFeatureError(
                f"This ZIP member uses {what} and records its size after its data, "
                f"which a pipe cannot read. {_COPY_HINT}",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.ZIP,
            )
        return replace(loc, compressed_size=_UNKNOWN_LENGTH)

    @override
    def _stored_size_so_far(
        self, member: ArchiveMember
    ) -> Callable[[], tuple[int, bool]] | None:
        data = self._current
        return data.stored_size if data is not None and data.entry.deferred else None

    @override
    def _payload_is_complete(self, loc: _ZipLocator, member: ArchiveMember) -> bool:
        return self._current is not None and not self._current.cut

    @override
    def _watch_zipcrypto_decoded(self, decoded: BinaryIO) -> BinaryIO:
        # Below the reader's own translation, so a mismatch reads as a password that may
        # be wrong. AES data is checked above this: :meth:`_verified_member_parts`.
        data = self._current
        if data is not None and data.entry.deferred:
            return _LateCheck(decoded, data)
        return self._scanned(decoded)

    def _scanned(self, decoded: BinaryIO) -> BinaryIO:
        """``decoded``, looked at for a link's data as the caller reads it, when
        the member at hand needs that."""
        data = self._current
        if data is None or (data.link_scan is None and not data.inflates):
            return decoded
        return cast("BinaryIO", _Scanned(decoded, data))

    @override
    def _verified_member_parts(
        self,
        decoded: BinaryIO,
        member: ArchiveMember,
        *,
        translate: ExceptionTranslator | None = None,
        rewind_warning: RewindWarning | None = None,
        seekable: bool | None = None,
    ) -> MemberStreamParts:
        data = self._current
        if data is None or not data.entry.deferred:
            return super()._verified_member_parts(
                self._scanned(decoded),
                member,
                translate=translate,
                rewind_warning=rewind_warning,
                seekable=seekable,
            )
        check = _LateCheck(decoded, data)
        return self._member_parts(
            cast("BinaryIO", _Lent(check) if data.unproven else check),
            member.name,
            verify_member=member,
            checks_content=True,
            translate=translate,
            rewind_warning=rewind_warning,
            seekable=seekable,
        )

    # -- the archive -------------------------------------------------------------------

    @override
    def _archive_comment(self) -> str | None:
        """``None`` until the index has been read, then the comment."""
        end = self._end_found
        return (
            self._members.decode_unflagged_comment(end.comment)
            if end is not None and end.comment
            else None
        )

    @override
    def _known_member_count(self) -> int | None:
        return len(self._listed) if self._settled else None

    @override
    def _cost_receipt(self) -> CostReceipt:
        return _ZIP_PIPE_COST

    @override
    def _close_archive(self) -> None:
        """Nothing to release: the base closes the source, the only handle."""
