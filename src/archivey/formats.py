"""The shared structures archivey reads formats with, open to formats from outside.

**Experimental.** This interface, and the names that exist only for it
(``FormatPolicy.replace``), is outside the stability
policy: any release may change or remove it, a patch release included, with no
deprecation warning first. Pin the exact archivey version a plugin is tested with.

A format that fits the model is two classes, whether it is built in (ISO 9660) or added
by a program or a separate package (a plugin). A handler declares the format: its
:class:`~archivey.ArchiveFormat`, file extensions and magic bytes, and opens a reader.
An :class:`IndexedFormatHandler` opens an :class:`IndexedReader` (a format with an
index: list the members first, then open any one of them); a
:class:`SequentialFormatHandler` opens a :class:`SequentialReader` (a format of header,
data, header, data, read in one forward pass, from a pipe too). The reader hands
archivey members and bytes; archivey does the rest the same way for every format: name
normalization and the name checks, listing limits, link resolution, safe extraction and
its limits, and the size and digest checks on member data. Formats that do not fit, or
need special features or more speed, are written against archivey's internal reader
classes instead.

A program registers a format with :func:`register_format`. An installed package adds its
formats by itself: archivey finds the package by its ``archivey.plugins`` entry point
and reads what it adds from a data file, its ``archivey-manifest.toml``, without running
it. The package's code runs when a call needs it to identify or read a file, and only
where the call's ``FormatPolicy(providers=)`` allows the package. :func:`list_providers`
lists the packages found, :func:`disable_autoload` turns this off, and
:func:`load_provider` then loads one by name. Plugin code runs in the caller's process
as trusted code: archivey's limits cover what the reader hands over, not the reader's
own parser.

A compression format, such as one a library outside archivey decodes, is one
:class:`CodecHandler` subclass, registered with :func:`register_codec`. archivey then
reads it as a single compressed file, around a TAR (``.tar.<ext>``) and around each
sequential format, and :meth:`ReaderContext.decompress` and :func:`~archivey.open_stream`
decode it.

A sequential format is also read inside each single-file compression stream archivey
decodes (``.cpio.gz``), and its walk can hand the rest of the archive to one of
archivey's codecs part-way (:meth:`ForwardStream.decompress`). Its walk can also read a
member that is an archive in turn, a ``.deb``'s ``data.tar.xz`` say, as members of its
own (:meth:`ForwardStream.take` and :meth:`ReaderContext.open_nested`), and an
indexed reader can read a member that is an archive the same way. A sequential
format whose library decodes each member hands archivey a stream of the decoded bytes
(:attr:`MemberSpan.data`) instead of a count of stored bytes. What the first version
leaves out: an indexed format inside a compression stream, self-extracting stubs,
multi-volume sets, and new diagnostic codes.

A format that can be encrypted sets :attr:`FormatHandler.supports_password` and, where a
unit needs the caller's password, hands archivey a :class:`NeedsPassword` request
instead of reading the password itself: archivey tries the caller's passwords on it, in
the same order and with the same messages as for a built-in format, and calls back with
the one that worked.
"""

from __future__ import annotations

import datetime
import functools
import io
import re
import struct
import warnings
from abc import ABC, abstractmethod
from collections.abc import (
    Callable,
    Generator,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import InitVar, dataclass, field
from enum import Enum
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    ClassVar,
    Concatenate,
    Generic,
    Literal,
    NamedTuple,
    ParamSpec,
    Protocol,
    TypeVar,
    cast,
    overload,
)

from archivey.config import ArchiveyConfig, DecoderLimits
from archivey.cost import ListingCost
from archivey.detection import DetectionConfidence
from archivey.diagnostics import DiagnosticCode, DiagnosticContext
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    PluginError,
    ResourceLimitError,
    StreamChecksumError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.arg_checks import check_bool
from archivey.internal.caller_stop import lost_bytes_on_interrupt
from archivey.internal.diagnostic_contexts import (
    ArchiveEofContext,
    ArchiveStructureContext,
    DigestContext,
    HeaderAmbiguityContext,
    MemberHeaderDamageContext,
    MemberHeaderRecordContext,
    MemberTimestampContext,
    NameEncodingContext,
    ReaderDisagreementContext,
    SpecialFileDataContext,
    UnexpectedNameDuplicateContext,
    UnknownMemberTypeContext,
    UnlistedDataContext,
    UnreadSessionContext,
    raw_name_to_base64,
)
from archivey.internal.filters import collision_key, extracted_segments
from archivey.internal.listing_limits import str_retained_bytes
from archivey.internal.manifest import API_VERSION
from archivey.internal.name_encoding import NameFallback
from archivey.internal.naming import normalize_member_name
from archivey.internal.nesting import NestDraws
from archivey.internal.overrides import override
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.plugin_errors import codec_plugin_error
from archivey.internal.reader_state import closed_reader_error
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.internal.salvage import WalkSalvage
from archivey.internal.streams.blocks import BlockStream
from archivey.internal.streams.helper_streams import (
    DecoderStream,
    PrefixedStream,
    ReadAtStream,
)
from archivey.internal.streams.streamtools import (
    ReadOnlyIOStream,
    ensure_bufferedio,
    is_seekable,
    resolve_seek as _resolve_seek,
)
from archivey.internal.streams.streamtools.binaryio import read_blocking, try_readinto
from archivey.internal.streams.streamtools.kept import KeptBytes, read_keeping
from archivey.internal.timestamps import (
    dos_to_datetime,
    filetime_to_datetime,
    unix_to_datetime,
)
from archivey.internal.trailing_scan import MAX_TRAILING_SCAN
from archivey.internal.unix_mode import special_file_type
from archivey.speedups import (
    BlockDecompress,
    BrotliFactory,
    Crc16,
    Crc32c,
    LzhFactory,
    LzwFactory,
    LzxFactory,
    SpeedupName,
    ZipLegacyFactory,
)
from archivey.terminal import quoted
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    BlockStart,
    CompressionAlgorithm,
    ExtraKey,
    MemberType,
    PasswordConfirmVerdict,
    SpecialFileType,
    StreamFormat,
)

__all__ = [
    "API_VERSION",
    "DEFAULT_TRAILING_SCAN",
    "ArchiveEofContext",
    "ArchiveStructureContext",
    "BlockStart",
    "CodecCall",
    "CodecHandler",
    "Decompressor",
    "DigestContext",
    "FormatHandler",
    "ForwardStream",
    "FrameCheck",
    "Hasher",
    "HeaderAmbiguityContext",
    "IndexedFormatHandler",
    "IndexedReader",
    "Magic",
    "MemberData",
    "MemberDigest",
    "MemberHeaderDamageContext",
    "MemberHeaderRecordContext",
    "MemberRecord",
    "MemberSpan",
    "MemberTimestampContext",
    "NameEncodingContext",
    "NativeError",
    "NeedsPassword",
    "PasswordConfirmVerdict",
    "ProbeContext",
    "ProviderInfo",
    "ProviderStatus",
    "ReadProgress",
    "ReadStream",
    "ReaderArchiveInfo",
    "ReaderContext",
    "ReaderDisagreementContext",
    "ReaderSource",
    "RestartableDecompressor",
    "SequentialFormatHandler",
    "SequentialReader",
    "SpanningCheck",
    "SpecialFileDataContext",
    "StoredMetadata",
    "StreamChecksumError",
    "TimeField",
    "UnexpectedNameDuplicateContext",
    "UnknownMemberTypeContext",
    "UnlistedDataContext",
    "UnreadSessionContext",
    "WatchedTake",
    "WrapperStream",
    "block_stream",
    "buffered_stream",
    "collision_key",
    "decoder_stream",
    "disable_autoload",
    "extracted_segments",
    "is_callback_error",
    "list_providers",
    "load_provider",
    "prefixed_stream",
    "raw_name_to_base64",
    "read_at_stream",
    "register_codec",
    "register_format",
    "resolve_seek",
    "str_retained_bytes",
    "unix_member_type",
]

# A module's import name, dotted or not: what ``ReaderContext.require_library`` takes.
_IMPORT_NAME = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)

TimeField = Literal["modified", "accessed", "created", "ctime"]
"""An ``ArchiveMember`` time field a reader sets with :meth:`ReaderContext.set_unix_time`,
:meth:`ReaderContext.set_dos_time` or :meth:`ReaderContext.set_filetime`."""


class Magic(NamedTuple):
    """Exact bytes at a fixed offset from the start of the archive."""

    offset: int
    data: bytes


LocatorT = TypeVar("LocatorT")
"""The type of a reader's locators: whatever it needs to find a member's data."""


class MemberRecord(NamedTuple, Generic[LocatorT]):
    """One member, as :meth:`IndexedReader.iter_members` yields it."""

    member: ArchiveMember
    """The member, with its public fields filled in. ``name`` is decoded, as the
    archive stores it; archivey normalizes it and reports the change, as for a
    built-in format, and normalizes a hard link's ``link_target`` the same way."""

    locator: LocatorT
    """Anything the reader needs to find the member's data again. archivey stores it
    and hands it back to :meth:`IndexedReader.open_member`."""

    unlocked: PasswordConfirmVerdict | None = None
    """For an encrypted member whose data the listing already unlocked (a whole
    encrypted image): how sure that unlock was. ``CONFIRMED`` makes the member's
    ``verified`` ``UNLOCKED`` from the listing. ``None`` (the default) makes no claim:
    an encrypted member stays ``NONE`` until a read proves more."""


@dataclass(frozen=True)
class StoredMetadata:
    """What a single-file format stores about the file it compressed, as
    :meth:`CodecHandler.stored_metadata` reads it from the file's first bytes.
    archivey puts it on the member; a field left ``None`` changes nothing.

    The member's ``name`` stays the one archivey gives every single file, from the
    source's own name, so a stored name cannot place the file elsewhere. A plugin's
    :meth:`CodecHandler.member_name` can rename the member, but only to one plain file
    name.
    """

    name: bytes | None = None
    """The stored file name, as bytes: the member's ``raw_name``, and decoded, the
    value of ``extra[name_key]``."""

    name_encoding: str | None = None
    """The text encoding the format declares for :attr:`name` (``"latin-1"``).
    ``None``: UTF-8. Bytes the encoding cannot decode are kept as surrogates
    (``surrogateescape``); a name it still cannot decode (an odd-length UTF-16 name)
    is a damaged header, and the record adds nothing."""

    name_key: str | None = None
    """The ``extra`` key the decoded name goes under (``"lzop.original_filename"``).
    Required with :attr:`name`."""

    modified: datetime.datetime | None = None
    """The stored modification time: the member's ``modified``."""

    mode: int | None = None
    """The stored permission bits (``stat.S_IMODE`` of a stored ``st_mode``): the
    member's ``mode``."""

    size: int | None = None
    """The decoded size the header declares, when a read raises unless the data
    decodes to exactly that size: the member's ``size``."""

    extra: Mapping[str, object] = field(default_factory=dict)
    """More values for the member's ``extra``, under the format's own keys."""

    def __post_init__(self) -> None:
        for label, value, kind in (
            ("name", self.name, bytes),
            ("name_encoding", self.name_encoding, str),
            ("name_key", self.name_key, str),
            ("modified", self.modified, datetime.datetime),
            ("mode", self.mode, int),
            ("size", self.size, int),
        ):
            if value is not None and (
                not isinstance(value, kind) or isinstance(value, bool)
            ):
                raise ValueError(
                    f"StoredMetadata's {label} must be {kind.__name__}, not "
                    f"{type(value).__name__}"
                )
        if not isinstance(self.extra, Mapping):
            raise ValueError(  # noqa: TRY004  # the record refuses with ValueError
                f"StoredMetadata's extra must be a mapping, not "
                f"{type(self.extra).__name__}"
            )
        if self.name is not None and self.name_key is None:
            raise ValueError("StoredMetadata with a name needs its name_key")
        if self.name_key is not None and self.name_key in self.extra:
            raise ValueError("StoredMetadata's extra repeats its name_key")
        if self.name_encoding is not None:
            try:
                # A trial decode also refuses codecs that are not text (rot13, hex).
                b"a".decode(self.name_encoding, "ignore")
            except LookupError:
                raise ValueError(
                    f"StoredMetadata's name_encoding is not a text encoding: "
                    f"{self.name_encoding}"
                ) from None
        if self.size is not None and self.size < 0:
            raise ValueError(f"StoredMetadata's size is negative: {self.size}")
        if self.mode is not None and not 0 <= self.mode <= 0o7777:
            raise ValueError(
                f"StoredMetadata's mode holds more than permission bits: {self.mode:o}"
            )


@dataclass(frozen=True)
class FrameCheck:
    """How to tell whether a frame carries a check, for a codec whose check is
    optional per frame (LZ4, whose frame header has a content-checksum flag), from
    :attr:`CodecHandler.frame_check`.

    ``judge`` gets each frame's first ``head`` bytes, once the decoder shows they are
    the frame's own: it still runs after taking them, or the frame ends at least
    ``head`` bytes long. A frame that ends before that is not judged, and counts as
    one without a check when it has content. The one exception is a frame shorter
    than ``head`` that fills a whole read before its end: it is judged on bytes past
    its end. ``judge`` returns ``True`` when the frame carries a check its decoder
    verifies, ``False`` when it carries none, ``None`` for a frame that holds no
    content (an LZ4 skippable frame).
    """

    head: int
    judge: Callable[[bytes], bool | None]


class Hasher(Protocol):
    """A running checksum, shaped like a ``hashlib`` object: ``hashlib.sha1()`` is
    one."""

    def update(self, data: bytes, /) -> None:
        """Add the next bytes of the member."""

    def digest(self) -> bytes:
        """The checksum of every byte added so far."""


class MemberDigest(NamedTuple):
    """A checksum the archive stores for a member, which archivey checks its bytes
    against as they are read.

    A mismatch raises ``CorruptionError`` when a read reaches the end, and a match
    counts as ``Verification.CHECKSUM``, as for a CRC-32 in ``ArchiveMember.hashes``.
    Bytes read again after a backward seek are not fed twice.

    A checksum the index stores, known when listing, goes in ``ArchiveMember.hashes``
    instead. A digest with a ``HashAlgorithm`` name that the listing lacks is added to
    ``ArchiveMember.hashes`` when the member is opened, so callers see it, as a
    built-in format adds a CRC-32 it reads from a local header. When both hold the
    same name, both values are checked: an index and a local header that disagree make
    the read fail, rather than one value silently replacing the other.
    """

    name: str
    """The checksum's name (``"crc32"``, ``"sha1"``), for messages and as its key.
    Ignoring case, it may appear once in ``MemberData.digests``. A name that is a
    ``HashAlgorithm`` value is computed by archivey."""

    expected: bytes
    """The value the archive stores, as ``digest()`` returns it (for ``"crc32"``, four
    big-endian bytes)."""

    new: Callable[[], Hasher] | None = None
    """Makes a fresh hasher: ``hashlib.sha1``, or a class of the plugin's own. Needed
    for a name archivey does not compute; for a ``HashAlgorithm`` name archivey uses
    its own hasher and does not call it. A refused digest (a repeated name, or no
    hasher for one archivey does not compute) raises ``PluginError`` when the member is
    opened."""


class MemberData(NamedTuple):
    """A member's data, as :meth:`IndexedReader.open_member` returns it."""

    stream: BinaryIO | io.RawIOBase
    """The member's decoded bytes, read from the start. archivey closes it. A stream
    that is neither an :class:`io.BufferedIOBase` nor one archivey made (a view, a
    :meth:`ReaderContext.decompress` result, :func:`block_stream`) may return fewer
    bytes than asked before the end, as an :class:`io.RawIOBase` may: archivey asks
    again for the rest. A buffered stream is taken at its word, as
    :class:`io.BufferedIOBase` promises: a short read from it is its end."""

    checked: bool = False
    """The stream checks its bytes itself, with a checksum the plugin's library
    computes inside it, and raises when it does not match once read to the end:
    ``StreamChecksumError``, or an ``EncryptionError`` with one as its cause. The
    member then counts as verified when a read reaches its end. A plugin that can
    compute the checksum but returns a raw stream uses ``digests`` instead."""

    digests: tuple[MemberDigest, ...] = ()
    """Checksums the archive stores for the member and the plugin reads when opening
    it, such as a local header's. A digest in ``ArchiveMember.hashes`` is checked
    too."""

    bounded: bool = False
    """The stream never returns more than ``ArchiveMember.size`` bytes: a decoder
    that stops at the size, or a library stream with the same promise, with nothing
    left to check after the last byte (an end marker, say). archivey sets
    it itself for a :meth:`ReaderSource.view` or a :func:`block_stream` no longer than
    the member. archivey then skips the
    one-byte read past the end that looks for extra data, which is a measurable part
    of opening a small member. A stream that ends early still raises
    ``TruncatedError``. Leave it ``False`` when unsure: archivey never hands over
    more than ``size`` bytes either way, but a stream that breaks the promise has
    its extra bytes go unreported, where they would raise ``CorruptionError``."""

    unlocked: PasswordConfirmVerdict | None = None
    """How sure the password that unlocked this stream is: the verdict archivey passed
    to :attr:`NeedsPassword.then`. With ``INCONCLUSIVE``, a digest archivey checks
    (``ArchiveMember.hashes``, ``digests``) that fails at the end raises the
    ``EncryptionError`` that says the password is wrong or the data damaged, and a
    stream closed before that digest is reached reports
    ``ENCRYPTED_MEMBER_UNVERIFIED``. ``None`` for data that is not encrypted."""

    ranges: tuple[tuple[int, int], ...] = ()
    """The spans ``(start, end)`` of the archive the stream reads, in archive
    offsets, end exclusive: the member's stored or compressed bytes. An archive read
    by range from an ``fsspec`` file system then fetches each span in one request (up
    to the largest fetch archivey makes) when the stream first reads it, not in steps
    that start small; any other source ignores them. They never change what a read
    returns, and a wrong one costs only a fetch. archivey learns them when
    ``open_member`` returns, so a read the plugin makes inside ``open_member`` is not
    covered.

    Leave it empty when the stream is a :meth:`ReaderSource.view`, or a
    :meth:`ReaderContext.decompress` over one: archivey then hints the view's span
    itself. A :func:`block_stream` whose blocks are such streams hints each block
    when it reads it. Set it for a stream from your own library, or to name more
    than the view (several extents)."""


class MemberSpan(NamedTuple):
    """One member, as :meth:`SequentialReader.walk` yields it: the member, and either
    how many of the stream's next bytes are its data (``data_length``), or a stream
    of its decoded data (``data``)."""

    member: ArchiveMember
    """The member, with its public fields filled in. ``name`` is decoded, as the
    archive stores it; archivey normalizes it and reports the change, as for a
    built-in format, and normalizes a hard link's ``link_target`` the same way. A
    ``FILE`` listed with no ``size`` gets ``data_length``."""

    data_length: int = 0
    """How many bytes after the header, from where the stream is when the span is
    yielded, are the member's data, stored as they are. archivey reads them or skips
    them; the walk resumes after them. For a ``FILE``, a ``size`` other than this
    raises ``PluginError``. A symlink's target, when
    :attr:`SequentialReader.link_target_in_data` says it is the data, is read from
    these bytes."""

    digests: tuple[MemberDigest, ...] = ()
    """Checksums the header stores for the member's data, checked as
    :attr:`MemberData.digests` are. One with a ``HashAlgorithm`` name is also listed
    in ``ArchiveMember.hashes``."""

    data: BinaryIO | io.RawIOBase | None = None
    """The member's decoded bytes, for a format whose library decodes each member
    (ACE, a libarchive wrapper), which has no stored bytes to describe with
    ``data_length``; that stays 0. The stream need only be good until the walk moves
    on: archivey reads what the caller leaves of it, up to the ``size`` you gave the
    member, before it asks the walk for the next member, so the library is past it, and
    then closes it. Data longer than that ``size`` raises ``CorruptionError``, and
    shorter ``TruncatedError`` when read; with no ``size`` the stream is read to its
    end. A short read is taken as for :attr:`MemberData.stream`.

    A member read out of order, or again, walks the archive again from the start to
    it, reading the members before it, as a solid archive does. Declare
    ``ReaderArchiveInfo(is_solid=True)`` from :meth:`SequentialReader.archive_info` so
    the cost receipt says so."""

    checked: bool = False
    """As :attr:`MemberData.checked`: ``data`` checks its bytes itself and raises when
    they do not match once read to the end, with an error :attr:`MemberData.checked`
    takes as a failed check (``StreamChecksumError``, or an ``EncryptionError`` with
    one as its cause). An error that ``translate_exception()`` turns into one of these
    counts too. That error is the member's alone: the walk goes on to the next member,
    so raise it only once the library is past this member's data. Only with ``data``:
    archivey refuses it on a span of stored bytes."""

    unlocked: PasswordConfirmVerdict | None = None
    """As :attr:`MemberRecord.unlocked`, for a member whose data the walk unlocked."""


class ReaderArchiveInfo(NamedTuple):
    """What the reader knows about the archive that archivey cannot work out."""

    is_solid: bool = False
    """Members share one decode, so opening them out of order is slow. For a
    :class:`SequentialFormatHandler` it also means the later headers sit inside that
    decode, so the cost receipt says listing needs decompression."""

    format_version: str | None = None
    comment: str | None = None
    extra: Mapping[str, object] = {}
    """Format-specific values, under keys that start with the format's name
    (``"ace.method"``)."""

    is_encrypted: bool = False
    """The member list itself is encrypted: a password is needed to list the archive,
    as for a 7z or RAR archive with encrypted headers. ``ArchiveInfo.is_encrypted``
    reports it. An archive whose members are encrypted but whose list is not says so on
    each member (``ArchiveMember.is_encrypted``) instead."""


UnlockedT = TypeVar("UnlockedT")
"""What one password unlocks for a reader: a derived key, a cipher state, a decrypted
header."""

ResultT = TypeVar("ResultT")
"""What the plugin call returns once the unit is unlocked: the reader, or a
:class:`MemberData`."""

# A format's options class (``ReaderContext.options``).
OptionsT = TypeVar("OptionsT")


@dataclass(frozen=True)
class NeedsPassword(Generic[UnlockedT, ResultT]):
    """A request for the caller's password, for one encrypted unit.

    A reader whose handler sets :attr:`FormatHandler.supports_password` hands one to
    archivey where a unit (a member, a payload, the whole archive) needs a password,
    instead of reading the password itself. archivey tries the caller's ``password=``
    on it: the password that last unlocked a unit of this archive first, then the
    passwords given, then the caller's password provider, one answer at a time,
    skipping one already tried. The reader writes only the check.

    How it is handed over:

    - :meth:`IndexedFormatHandler.open` and :meth:`IndexedReader.open_member` return it,
      with ``then``, in place of the reader or the :class:`MemberData`. archivey calls
      ``then(unlocked, verdict)``, which returns what the call would have (or another
      request, for a second key).
    - :meth:`IndexedReader.iter_members` and :meth:`SequentialReader.walk` yield it,
      with no ``then``, and get ``(unlocked, verdict)`` back from the ``yield``:
      ``params, verdict = yield NeedsPassword(...)``.

    archivey raises the errors, the same for every format, all ``EncryptionError``:
    "{what} is encrypted: pass password= to read it" when no password was given; "Wrong
    password for {what}" when ``check`` rejected every one; and "Wrong password for
    {what}, or its data is damaged" when ``full_check`` rejected at least one, since a
    checksum fails under the right password too when the unit is damaged. An exception
    from ``check``, ``full_check`` or ``then`` ends the search and goes through
    ``translate_exception`` like any other.
    """

    what: str
    """Names the unit in archivey's messages: ``"makeself payload 2"``, ``"the disk
    image"``, a member's name."""

    check: Callable[[bytes], tuple[UnlockedT | None, PasswordConfirmVerdict]]
    """Tries one password and returns what it unlocked, with a
    :class:`PasswordConfirmVerdict`. ``CONFIRMED`` wins at once. ``INCONCLUSIVE`` is set
    aside while the other passwords given are tried. ``REJECTED`` (with ``None``) moves
    on to the next. Call :meth:`ReaderContext.charge_key_derivation` in it, before a
    key derivation."""

    full_check: (
        Callable[[bytes], tuple[UnlockedT | None, PasswordConfirmVerdict]] | None
    ) = None
    """A slower check that settles a password ``check`` left ``INCONCLUSIVE``: decode
    the whole unit and test its checksum, say. archivey runs it when several passwords
    given pass ``check``, when one alone does while the provider could still be
    asked, and on each provider answer that passes ``check``. It exists only where the
    reader can read the unit again."""

    member: ArchiveMember | None = None
    """The member the unit belongs to, which the password provider is shown
    (``PasswordRequest.member``), or ``None`` for a unit of the whole archive."""

    then: Callable[[UnlockedT, PasswordConfirmVerdict], ResultT] | None = None
    """For a returned request: called with what the winning password unlocked and the
    verdict it won with, and returns the reader or the :class:`MemberData` (or another
    request). ``None`` for a yielded request."""


# How far back a deflate block refers.
_DEFLATE_WINDOW = 32 * 1024

DEFAULT_TRAILING_SCAN = MAX_TRAILING_SCAN
"""How far past an archive's end archivey looks for bytes that are not zero padding:
1 MiB, the distance its own readers look past ZIP, 7z, RAR, TAR, ISO, cpio and
makeself archives, and :meth:`ReaderSource.first_nonzero`'s default."""


class ReadProgress(Protocol):
    """Reports the reads of a file the plugin opens itself to the caller's
    ``on_source_read`` (:meth:`ReaderSource.read_progress`)."""

    def report(self, position: int, n: int, *, at_end: bool = False) -> None:
        """``n`` bytes were read; ``position`` is the position in the file just
        after the read. ``at_end`` says the read met the file's end. When the
        caller's ``on_source_read`` raises, this call raises the same error, and so
        does every later call: stop reading the file."""
        ...


class ReaderSource:
    """The archive's bytes for an indexed reader. Always seekable.

    archivey builds it. Each :meth:`view` has its own position, so two member streams
    open at the same time do not move each other.
    """

    # Where this source's byte 0 sits in the file: nonzero for a format read behind a
    # self-extracting stub, whose reader sees the archive alone (:meth:`file_offset`).
    # Set by archivey only.
    _origin: int = 0
    # The resources of the program at the file's start, for the reader of a format
    # stored in one (:meth:`first_nonzero`). Set by archivey only.
    _program: ProgramResources | None = None
    # Tells archivey that ``[start, end)`` of this source is read next, so a remote
    # source fetches the span in one request (``ArchiveSource.will_read``). Set by
    # archivey only, for its built-in readers, and only on a remote source: ``None``
    # elsewhere, so a reader gathers no hints that would change nothing.
    _will_read: Callable[[int, int], None] | None = None
    # Gives a reporter for ``on_source_read`` for another file that holds
    # the archive's bytes (a ``.cue`` sheet's track), named and sized; ``None`` or
    # returning ``None`` when the source does not report. Set by archivey only.
    _progress_reporter: Callable[[str | None, int | None], Any] | None = None

    def __init__(
        self,
        view: Callable[[int, int | None], BinaryIO],
        size: int | None,
        path: Path | None,
        read_at: Callable[[int, int], bytes],
    ) -> None:
        self._view = view
        self._size = size
        self._path = path
        self._read_at = read_at

    @property
    def size(self) -> int | None:
        """The archive's length in bytes, when it is known without reading it all."""
        return self._size

    @property
    def path(self) -> Path | None:
        """The file the archive was opened from, for a library that needs a name. It is
        absolute, so it names the same file after the program changes directory (the
        archive's own name stays as given). ``None`` for a stream."""
        return self._path

    def view(self, start: int, length: int | None = None) -> BinaryIO:
        """A seekable stream over ``length`` bytes from ``start`` (to the end when
        ``None``), with its own position. Close it when done."""
        return self._view(start, length)

    def read_at(self, offset: int, n: int) -> bytes:
        """Up to ``n`` bytes from ``offset``; fewer only at the end of the archive.
        Cheaper than a :meth:`view` for small reads: no stream is built."""
        return self._read_at(offset, n)

    def read_exact(self, offset: int, n: int) -> bytes:
        """``n`` bytes from ``offset``, or ``TruncatedError`` when the archive ends
        first: for a parser, whose next ``struct.unpack`` would otherwise fail on a
        short read with an error that is not archivey's."""
        data = self.read_at(offset, n)
        if len(data) < n:
            raise TruncatedError(
                f"the archive ends {len(data)} bytes into the {n} bytes at offset "
                f"{self._origin + offset}"
            )
        return data

    def read_struct(self, offset: int, fmt: str | struct.Struct) -> tuple[Any, ...]:
        """``struct.unpack(fmt, ...)`` of the bytes at ``offset``, read with
        :meth:`read_exact`: a field the archive ends inside raises ``TruncatedError``.
        ``fmt`` is a format string or a ``struct.Struct``; a bad format is the
        plugin's own ``struct.error``."""
        if isinstance(fmt, struct.Struct):
            return fmt.unpack(self.read_exact(offset, fmt.size))
        return struct.unpack(fmt, self.read_exact(offset, struct.calcsize(fmt)))

    def view_spans(self, spans: Sequence[tuple[int | None, int]]) -> BinaryIO:
        """One seekable stream over several runs of bytes, read back to back: for a
        file whose data the archive keeps in more than one place (an ISO file in
        several extents). Each span is ``(offset, length)``: ``length`` bytes from
        ``offset`` of this source, or ``length`` zero bytes when ``offset`` is
        ``None`` (a run the format leaves unrecorded). A span that runs past the
        source's end ends the stream there, and the spans after it are dropped. When
        the source's size is not known, reading into the short span raises
        ``TruncatedError`` instead. Either way, no byte shows at another span's place.
        Closing the stream closes the views it made. No spans give an empty stream."""
        from archivey.internal.volumes import JoinedViews, ZeroRun

        parts: list[BinaryIO] = []
        try:
            for offset, length in spans:
                if offset is None:
                    parts.append(cast(BinaryIO, ZeroRun(length)))
                    continue
                view = self.view(offset, length)
                parts.append(view)
                # A view stops at the source's end: a short one ends the stream here.
                present = view.seek(0, io.SEEK_END)
                view.seek(0)
                if present < length:
                    break
            if not parts:
                return self.view(0, 0)
            # One span returns its view, unless the source's size is unknown: then a
            # short span is found only by reading it, which the joined view checks.
            if len(parts) == 1 and (
                self._size is not None or isinstance(parts[0], ZeroRun)
            ):
                return parts[0]
            return JoinedViews(parts)
        except BaseException:
            for part in parts:
                part.close()
            raise

    def file_offset(self, offset: int) -> int:
        """``offset`` in this source as an offset in the file, for an error message.

        They differ when the archive sits behind a self-extracting stub: the reader
        then sees the archive alone, and a person reads the file from its first byte.
        A message that names a place in the file names this one, as archivey's own
        messages do. Every other offset the reader gives or takes stays the source's.
        """
        return self._origin + offset

    def first_nonzero(
        self,
        start: int,
        length: int = DEFAULT_TRAILING_SCAN,
        *,
        archive_end: int | None = None,
    ) -> int | None:
        """The position in the source of the first non-zero byte at or after
        ``start``, or ``None`` when every byte up to ``length`` bytes past ``start``,
        or up to the source's end if that comes first, is zero. Subtract ``start``
        for the length of the zero padding before it.

        For a format whose structure says where the archive ends: bytes after that
        end that are not zero padding are reported as
        ``DiagnosticCode.ARCHIVE_TRAILING_DATA``, a warning by default, as
        archivey's own readers report them, with an
        :class:`~archivey.formats.ArchiveEofContext` whose ``expected_marker`` is
        ``"zeros_to_eof"``. The scan reads in bounded chunks.

        ``archive_end`` is where the archive ends, for a format that a Windows
        self-extractor holds as one of its resources (CAB): more of the program then
        follows the archive, and its bytes are not trailing data. With it, a byte that
        belongs to the program is passed over, and the search goes on after the
        program, so the position returned can lie more than ``length`` bytes past
        ``start``. It changes nothing for an archive that is not inside such a program.
        """
        from archivey.internal.trailing_scan import first_nonzero_offset

        with self.view(start) as view:
            found = first_nonzero_offset(view, limit=length)
        if found is None:
            return None
        found += start
        if archive_end is not None and self._program is not None:
            after = self._program.data_after(
                self._origin + archive_end, self._origin + found, in_section=True
            )
            found = None if after is None else after - self._origin
        return found

    @property
    def max_read_hints(self) -> int:
        """How many spans given to :meth:`will_read` the source keeps at once: more
        than 0 only for a remote source, which fetches each span in one request. A
        reader gathers hints only when this is above 0, since they change nothing
        elsewhere."""
        from archivey.internal.remote import MAX_PENDING_HINTS

        return 0 if self._will_read is None else MAX_PENDING_HINTS

    def will_read(self, start: int, end: int) -> None:
        """Say that bytes ``start`` up to ``end`` (exclusive) of the source are read
        soon, so a remote source fetches them in one request: a cluster of
        directories a listing reads next, say. A hint never changes a result, and
        does nothing when :attr:`max_read_hints` is 0. A member's own spans go in
        :attr:`MemberData.ranges` instead."""
        hint = self._will_read
        if hint is not None:
            hint(start, end)

    def read_progress(self, name: str | None, size: int | None) -> ReadProgress | None:
        """What reports the reads of a file the plugin opens itself, which holds the
        archive's bytes (the track file a ``.cue`` sheet names), to the caller's
        ``on_source_read``: ``name`` and ``size`` name the file in each report.
        ``None`` when the caller asked for no reports. Call its
        :meth:`~ReadProgress.report` after each read of the file.

        archivey opens no such file for the plugin: the ``.cue`` reader opens its
        track files with ``os.open``, so it finds them only on local disk.
        """
        reporter = self._progress_reporter
        return None if reporter is None else reporter(name, size)


class ForwardStream:
    """The archive's bytes for a sequential reader, read forward from the start.

    archivey builds it, over a pipe as well as a file. :meth:`SequentialReader.walk`
    reads headers from it. A member's data is not the walk's to read: archivey reads
    or skips it before the walk resumes.
    """

    def __init__(
        self,
        read: Callable[[int], bytes],
        skip: Callable[[int, int], None],
        decompress: Callable[[int, StreamFormat], ForwardStream] | None = None,
    ) -> None:
        self._read_fn = read
        self._skip_fn = skip
        self._decompress_fn = decompress
        self._offset = 0
        # Set when an interrupt (Ctrl-C) stopped a read or a skip: every later call
        # that moves the stream raises (``_lost_on_interrupt``).
        self._position_lost = False
        # Set once decompress() has handed the rest of the bytes to a decoded stream.
        self._handed_off = False
        # The stream take() returned last, until the walk moves past its bytes.
        self._taken: _TakenBytes | _TakenView | None = None
        # Bytes counted in ``_offset`` that are not skipped yet (``_skip_later``).
        self._owed = 0
        # Internal, set by the adapter; not for plugins. ``_view_fn(offset, n)``
        # returns a seekable view of the archive's ``n`` bytes at ``offset``, or of
        # those before the source's end, and how many bytes the view holds, when
        # the stream reads a seekable source of its own (a plain file, not a pipe
        # or a decoded layer; ``_view_of_taken``). ``None`` when the source's size is
        # not known, or it holds none of them.
        self._view_fn: Callable[[int, int], tuple[BinaryIO, int] | None] | None = None
        # ``_pass_view_fn(offset)`` moves the stream to ``offset``, the end of such a
        # view, in a streaming walk; ``None`` where ``skip`` seeks anyway.
        self._pass_view_fn: Callable[[int], object] | None = None
        # Internal, set with ``_view_fn`` on random access: moves what the stream reads
        # to an offset (``take_watched``).
        self._seek_fn: Callable[[int], object] | None = None
        # Internal, set by the adapter: one read of up to ``n`` bytes that waits only
        # while nothing has arrived (``read1``). ``None`` reads as ``read`` does.
        self._read1_fn: Callable[[int], bytes] | None = None

    @property
    def offset(self) -> int:
        """How many bytes of the archive have been read or skipped so far: the offset
        of the next byte."""
        return self._offset

    def read(self, n: int) -> bytes:
        """Up to ``n`` bytes; fewer only at the end of the archive."""
        # A ValueError, here and in read1(), skip() and take(), not a PluginError: the
        # size may come from a damaged file, so the plugin's translate_exception() may
        # map it.
        if n < 0:
            raise ValueError(f"ForwardStream.read() takes a size of 0 or more, got {n}")
        self._check_can_move()
        if not n:
            # Moves no bytes, so an open take() stays open.
            return b""
        self._end_take()
        self._pay_owed()
        try:
            data = self._read_fn(n)
            self._offset += len(data)
            return data
        except BaseException as exc:
            self._lost_on_interrupt(exc)
            raise

    def read1(self, n: int) -> bytes:
        """Up to ``n`` bytes, as they have arrived: it waits only while there are none,
        where :meth:`read` waits for all ``n``. ``b""`` only at the end of the archive;
        a shorter result says nothing about the end.

        For a consumer that takes the bytes as they come, such as a decoder's input:
        with a pipe whose writer keeps it open, it then reads what was written.
        """
        if n < 0:
            raise ValueError(
                f"ForwardStream.read1() takes a size of 0 or more, got {n}"
            )
        self._check_can_move()
        if not n:
            return b""
        self._end_take()
        self._pay_owed()
        try:
            data = (self._read1_fn or self._read_fn)(n)
            self._offset += len(data)
            return data
        except BaseException as exc:
            self._lost_on_interrupt(exc)
            raise

    def read_exact(self, n: int) -> bytes:
        """``n`` bytes, or ``TruncatedError`` when the archive ends first."""
        start = self._offset
        data = self.read(n)
        if len(data) < n:
            raise TruncatedError(
                f"the archive ends {len(data)} bytes into the {n} bytes at offset "
                f"{start}"
            )
        return data

    def read_struct(self, fmt: str | struct.Struct) -> tuple[Any, ...]:
        """``struct.unpack(fmt, ...)`` of the next bytes, read with
        :meth:`read_exact`."""
        if isinstance(fmt, struct.Struct):
            return fmt.unpack(self.read_exact(fmt.size))
        return struct.unpack(fmt, self.read_exact(struct.calcsize(fmt)))

    def skip(self, n: int) -> None:
        """Move past ``n`` bytes (padding, say) without returning them.
        ``TruncatedError`` when the archive ends first."""
        if n < 0:
            raise ValueError(f"ForwardStream.skip() takes a size of 0 or more, got {n}")
        self._check_can_move()
        if not n:
            return
        self._end_take()
        self._pay_owed()
        try:
            self._skip_fn(self._offset, n)
            self._offset += n
        except BaseException as exc:
            self._lost_on_interrupt(exc)
            raise

    def take(self, n: int) -> BinaryIO:
        """The next ``n`` bytes as a stream of their own, read forward: a member that
        is an archive in turn, to hand :meth:`ReaderContext.open_nested`.

        The stream reads the archive's bytes as they come, from a pipe too, so nothing
        is held in memory. It ends after ``n`` bytes, or raises ``TruncatedError`` where
        the archive ends first. The walk resumes after the ``n`` bytes: the next
        :meth:`read`, :meth:`skip`, :meth:`take` or :meth:`decompress` first skips what
        the stream left unread, and the stream reads nothing after that. A
        :meth:`read` or :meth:`skip` of 0 bytes moves nothing and leaves the stream
        open.
        """
        if n < 0:
            raise ValueError(f"ForwardStream.take() takes a size of 0 or more, got {n}")
        self._check_can_move()
        self._end_take()
        self._pay_owed()
        taken = self._taken = _TakenBytes(self, n)
        # Unbuffered, so that a read after the walk moved on raises at once rather than
        # returning what a buffer pulled in earlier.
        return cast(BinaryIO, taken)

    def _end_take(self) -> None:
        """Move past what the last :meth:`take` left unread, and close it."""
        taken = self._taken
        if taken is None:
            return
        self._taken = None
        left = taken.end - self._offset
        taken.ended = True
        if isinstance(taken, _TakenView):
            # Nothing reads a view once the walk is past its bytes, also when the inner
            # reader stopped before its own close.
            taken.close()
            if self._pass_view_fn is not None:
                try:
                    self._pass_view_fn(taken.end)
                    self._offset = taken.end
                except BaseException as exc:
                    self._lost_on_interrupt(exc)
                    raise
                return
        if left:
            try:
                self._skip_fn(self._offset, left)
                self._offset += left
            except BaseException as exc:
                self._lost_on_interrupt(exc)
                raise

    def decompress(self, stream_format: StreamFormat) -> ForwardStream:
        """The rest of the archive, from :attr:`offset` on, decoded as a
        ``stream_format`` compression stream (``StreamFormat.GZIP``, ``XZ``, ``ZSTD``,
        …, or the stream format of a codec added with
        :func:`register_codec`): the payload of an RPM after its headers, say.

        Read the archive from the returned stream after this call: this one refuses
        further reads. Its :attr:`offset` counts decoded bytes from 0, and the members
        the walk yields from then on are read from the decoded bytes, from a pipe too.
        archivey decodes with its own codecs, under the caller's decoder limits and
        the decompression-ratio guard. The compression stream is taken to run to the
        end of the archive: bytes after its end are reported with
        ``ARCHIVE_TRAILING_DATA``, as after the end of a ``.gz`` file, not refused.

        archivey cannot know the archive is solid before the walk gets here, so a
        format that decompresses part-way says so from
        :meth:`SequentialReader.archive_info` with ``ReaderArchiveInfo(is_solid=True)``,
        and the cost receipt (solid access, listing that needs decompression, or an
        indexed listing for a reader with :attr:`SequentialReader.data_on_demand`) is
        right from the open.

        The caller's ``FormatPolicy`` holds here as for a member: under
        ``providers={"archivey"}`` a plugin's stream raises ``UnsupportedFeatureError``,
        and a package the policy turns off (``exclude_libraries`` or ``only_libraries``)
        reads as missing. ``only`` and the
        format entries of ``exclude`` do not apply, since they check only the file the
        call opens. A :class:`~archivey.types.CompressionAlgorithm` in ``exclude`` does: a
        format whose method it lists (``StreamFormat.XZ`` under
        ``exclude={CompressionAlgorithm.XZ}``) raises ``UnsupportedFeatureError``.

        Raises ``PluginError`` for a format that is not a compression stream
        (``UNCOMPRESSED``) or when this stream has already handed off, and
        ``ArchiveyUsageError`` when it was not built by archivey.
        """
        self._check_can_move()
        self._end_take()
        self._pay_owed()
        if self._decompress_fn is None:
            raise ArchiveyUsageError(
                "this ForwardStream was not built by archivey and cannot decompress"
            )
        decoded = self._decompress_fn(self._offset, stream_format)
        self._handed_off = True
        return decoded

    def _move_to(self, offset: int, seek: Callable[[int], object]) -> None:
        """Move the stream to ``offset``, back or forward, with ``seek`` moving what
        it reads there. Internal (salvage: a walk moving to a header its search
        found); not for plugins, whose walks read forward."""
        self._check_can_move()
        self._end_take()
        # A skip not paid yet is dropped: the stream is moved from where it is.
        self._owed = 0
        try:
            seek(offset)
            self._offset = offset
        except BaseException as exc:
            self._lost_on_interrupt(exc)
            raise

    def take_watched(
        self, n: int, update: Callable[[bytes], object], *, unread: int = 0
    ) -> WatchedTake | None:
        """:meth:`take`, for a reader that also needs the bytes itself, to check a
        digest over an inner archive as stored (makeself): ``update`` is called with
        them, each once and in order, as they are read.

        Wrapping what :meth:`take` returns would give the reader the bytes too, but
        :meth:`ReaderContext.open_nested` would then read the wrapper forward only.
        Through this, the inner archive keeps the random access it has over a
        :meth:`take`. Hand it :attr:`WatchedTake.stream`, and call
        :meth:`WatchedTake.finish` once the inner archive is read.

        ``unread`` steps back over that many bytes first, ones the walk read while it
        looked for the end of a header.

        ``None``, with the stream left where it was, when the bytes cannot be read
        twice (a pipe, a streaming open, decoded bytes) or the archive ends before
        them: use :meth:`take` then, with a wrapper that follows the bytes.

        When the archive ends inside the bytes, :attr:`WatchedTake.stream` holds those
        there are, and ends with no error. :meth:`ReaderContext.open_nested` raises
        ``TruncatedError`` after the inner archive's members, and so does
        :meth:`WatchedTake.finish`.
        """
        if n < 0 or unread < 0:
            raise ValueError(
                "ForwardStream.take_watched() takes sizes of 0 or more, got "
                f"{n} and unread={unread}"
            )
        self._check_can_move()
        # Before the offset is read: the last take()'s bytes are behind it only now.
        self._end_take()
        view_fn, seek = self._view_fn, self._seek_fn
        if view_fn is None or seek is None:
            return None
        start = self._offset - unread
        if self._owed or start < 0:
            return None
        # Checked before the stream moves, so that None leaves it where it was.
        there = view_fn(start, n)
        if there is None:
            return None
        there[0].close()
        if unread:
            self._move_to(start, seek)
        taken = cast("_TakenBytes", self.take(n))
        watch = taken.watch = _TakeWatch(update, start)
        data = _view_of_taken(cast(BinaryIO, taken))

        def finish() -> None:
            left = start + n - watch.seen
            if not left:
                return
            rest = view_fn(watch.seen, left)
            if rest is not None:
                with rest[0] as view:
                    while chunk := view.read(min(left, _WATCH_READ)):
                        watch.saw(watch.seen, chunk)
                        left -= len(chunk)
            if left:
                raise TruncatedError(
                    f"the archive ends {left} bytes before offset {start + n}, "
                    f"inside the {n} bytes at offset {start}"
                )

        return WatchedTake(data, finish)

    def _skip_later(self, n: int) -> None:
        """Count ``n`` bytes as skipped, and skip them only before the next read,
        skip, take or decompress. Internal (salvage: archivey moving past the data of
        a member the walk found but could not confirm). The walk moves back into that
        data with :meth:`_move_to` to search on, which drops the skip, so a decoded
        layer does not decode the data only to seek back into it."""
        self._check_can_move()
        self._end_take()
        self._owed += n
        self._offset += n

    def _pay_owed(self) -> None:
        """Skip what :meth:`_skip_later` left, from where the stream really is."""
        owed = self._owed
        if owed:
            self._owed = 0
            try:
                self._skip_fn(self._offset - owed, owed)
            except BaseException as exc:
                self._lost_on_interrupt(exc)
                raise

    def _lost_on_interrupt(self, exc: BaseException) -> None:
        """After ``exc`` stopped a read or a skip of the stream: an interrupt (Ctrl-C)
        may have landed after bytes left the stream below and before the line that
        counts them, here or in any layer under this one (a read-ahead buffer, a
        decoder, a count). A forward read cannot ask for them again, and a layer
        that lost them answers with a position that looks right. So the stream is
        not asked: every later call that moves it raises ``ArchiveyUsageError``,
        as a read of a pipe does after one that failed (member-streams.md, §3)."""
        if lost_bytes_on_interrupt(exc):
            self._position_lost = True

    def _check_can_move(self) -> None:
        if self._position_lost:
            raise ArchiveyUsageError(
                "Cannot read on in this archive: an interrupt stopped a read part "
                "way, and nobody knows how many bytes that read took. Open the "
                "archive again."
            )
        if self._handed_off:
            raise PluginError(
                "the rest of this stream was handed to decompress(): read the stream "
                "it returned"
            )


# One read of ``WatchedTake.finish``.
_WATCH_READ = 256 * 1024


class WatchedTake:
    """What :meth:`ForwardStream.take_watched` returns. archivey makes it."""

    __slots__ = ("_finish", "stream")

    stream: BinaryIO
    """The bytes, to hand :meth:`ReaderContext.open_nested`."""

    def __init__(self, stream: BinaryIO, finish: Callable[[], None]) -> None:
        self.stream = stream
        self._finish = finish

    def finish(self) -> None:
        """Give ``update`` the bytes it has not had: those nothing read, and those read
        out of order. Call it once the inner archive is read, before the walk reads on.
        ``TruncatedError`` when the archive ends inside them."""
        self._finish()

    def over(
        self, data: BinaryIO, damage: Callable[[], CorruptionError | None]
    ) -> BinaryIO:
        """``data``, a seekable stream your reader built over :attr:`stream` (the
        bytes decrypted, say), as the stream to hand :meth:`ReaderContext.open_nested`,
        so that the inner archive is read with random access through it too.

        The inner reader closes neither stream: read ``data`` to its end afterwards if
        you check it, then close :attr:`stream`. Reads raise ``PluginError`` once
        :attr:`stream` is closed or the walk moved past it.

        ``data`` must not raise when it finds its own bytes damaged: a decompressor that
        reads with random access drops what it decoded before an error of its source.
        End the data there, and have ``damage`` return the error. An error from reading
        a member's data is then raised as that one, and your walk raises it itself.

        ``PluginError`` when ``data`` cannot seek, or when this ``WatchedTake`` is not
        one that :meth:`ForwardStream.take_watched` returned."""
        under = self.stream
        if not isinstance(under, _TakenView):
            raise PluginError(
                "over() is for a WatchedTake that ForwardStream.take_watched() returned"
            )
        if not data.seekable():
            raise PluginError("WatchedTake.over() takes a stream that can seek")
        return cast(BinaryIO, _TakenLayer(under, data, damage))


class _TakeWatch:
    """Gives ``update`` every byte of a taken range once, in order, as reads reach
    it (``ForwardStream.take_watched``). ``seen`` is the offset it is up to. A read
    past it leaves a gap, which waits for a later read or for ``finish``."""

    __slots__ = ("_update", "seen")

    def __init__(self, update: Callable[[bytes], object], start: int) -> None:
        self._update = update
        self.seen = start

    def saw(self, offset: int, data: bytes) -> None:
        """A read returned ``data`` from ``offset``."""
        new = offset + len(data) - self.seen
        if offset <= self.seen and new > 0:
            self.seen += new
            self._update(data if new == len(data) else data[-new:])


class _TakenBytes(io.BufferedIOBase):
    """What :meth:`ForwardStream.take` reads: the next bytes of its stream, up to
    ``end``. ``read`` and ``readinto`` fill what they ask for, up to ``end``;
    ``read1`` gives what has arrived, for an inner archive read from a pipe."""

    def __init__(self, forward: ForwardStream, n: int) -> None:
        self._forward = forward
        self.start = forward.offset
        self.end = forward.offset + n
        # Set once the walk moved past these bytes: a read then is a plugin bug.
        self.ended = False
        # What follows the reads of these bytes (``ForwardStream.take_watched``).
        self.watch: _TakeWatch | None = None

    @override
    def readable(self) -> bool:
        return True

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        left = self._left()
        want = left if n is None or n < 0 else min(n, left)
        parts = []
        while want:
            data = self._step(self._forward._read_fn, want, started=bool(parts))
            if not data:
                break
            parts.append(data)
            want -= len(data)
        return parts[0] if len(parts) == 1 else b"".join(parts)

    @override
    def read1(self, n: int = -1, /) -> bytes:
        left = self._left()
        want = min(n if n >= 0 else _WATCH_READ, left)
        forward = self._forward
        return self._step(forward._read1_fn or forward._read_fn, want) if want else b""

    @override
    def readinto(self, buffer: Any, /) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    @override
    def readinto1(self, buffer: Any, /) -> int:
        data = self.read1(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def _left(self) -> int:
        self._checkClosed()
        if self.ended:
            raise PluginError(
                "the stream ForwardStream.take() returned was read after the walk "
                "moved past its bytes"
            )
        self._forward._check_can_move()
        return self.end - self._forward._offset

    def _step(
        self, read: Callable[[int], bytes], n: int, *, started: bool = False
    ) -> bytes:
        """One read of the walk's stream. At its end the bytes read before (``started``)
        come first, and the next read raises."""
        forward = self._forward
        try:
            data = read(n)
            if data:
                if self.watch is not None:
                    self.watch.saw(forward._offset, data)
                forward._offset += len(data)
                return data
        except BaseException as exc:
            forward._lost_on_interrupt(exc)
            raise
        if started:
            return b""
        raise TruncatedError(
            f"the archive ends at offset {forward._offset}, inside the "
            f"{self.end - forward._offset} bytes up to offset {self.end}"
        )


class _TakenView(io.BufferedIOBase):
    """A seekable view of the bytes a :meth:`ForwardStream.take` stream holds, up to
    ``end``, read at its own position (``_view_of_taken``). Internal.

    Its reads are full-count, as the shared view under it is over the archive's
    source, so the inner reader's source takes it as it is: a ``BufferedReader``
    in front would read a whole buffer (128 KiB from Python 3.15) at each of a
    salvage walk's seeks (``_FileWindow``)."""

    # What close() reads, set before __init__ runs.
    _view: BinaryIO | None = None

    def __init__(
        self,
        view: BinaryIO,
        start: int,
        end: int,
        size: int,
        watch: _TakeWatch | None = None,
    ) -> None:
        self._view = view
        # What follows the reads (``ForwardStream.take_watched``), told each one's
        # offset in the walk's stream.
        self._watch = watch
        self.end = end
        # The view's length, the bytes ``_view_fn`` checked the source holds, fewer
        # than up to ``end`` when it ends inside them (``check_whole``): the inner
        # reader's source takes it as a fact (``ArchiveSource.for_stream``), so a
        # plain TAR's salvage walk seeks past data it does not need, as on a file of
        # its own. None in a ``_TakenLayer``.
        self.size: int | None = size
        self._start = start
        # Set once the walk moved past these bytes: a read then is a bug.
        self.ended = False

    def check_whole(self) -> None:
        """Raise ``TruncatedError`` when the archive ends inside these bytes. The view
        ends there with no error, so an inner archive cut between two of its members
        can look whole."""
        if self.size is not None and self._start + self.size < self.end:
            raise TruncatedError(
                f"the archive ends at offset {self._start + self.size}, inside the "
                f"{self.end - self._start} bytes up to offset {self.end}"
            )

    def gone(self) -> bool:
        """Whether the walk moved past these bytes."""
        return self.ended

    def _check(self) -> None:
        if self.gone():
            raise PluginError(
                "the stream ForwardStream.take() returned was read after the walk "
                "moved past its bytes"
            )

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return True

    @override
    def readinto(self, buffer: Any) -> int:
        data = self.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        self._check()
        assert self._view is not None
        wanted = -1 if size is None else size
        watch = self._watch
        if watch is None:
            return self._view.read(wanted)
        at = self._start + self._view.tell()
        data = self._view.read(wanted)
        watch.saw(at, data)
        return data

    @override
    def read1(self, size: int = -1, /) -> bytes:
        return self.read(size)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._check()
        assert self._view is not None
        return self._view.seek(offset, whence)

    @override
    def tell(self) -> int:
        assert self._view is not None
        return self._view.tell()

    @override
    def close(self) -> None:
        if not self.closed and self._view is not None:
            self._view.close()
        super().close()


class _TakenLayer(_TakenView):
    """``data``, a seekable stream that decodes ``under``, in ``under``'s place as the
    inner archive's bytes (:meth:`WatchedTake.over`). Internal.

    Its length is not known, and finding its end may decode all of it. It closes neither
    stream: the reader that built the layer reads it to its end after the inner reader
    is done."""

    # Asked by ``archivey.internal.source.seek_is_expensive``.
    seek_is_expensive = True

    def __init__(
        self,
        under: _TakenView,
        data: BinaryIO,
        damage: Callable[[], CorruptionError | None],
    ) -> None:
        self._view = data
        self.damage = damage
        self._under = under
        self._watch = None
        self.end = under.end
        self.size = None

    @override
    def gone(self) -> bool:
        return self._under.ended or self._under.closed

    @override
    def check_whole(self) -> None:
        self._under.check_whole()

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        self._check()
        assert self._view is not None
        left = -1 if size is None or size < 0 else size
        parts: list[bytes] = []
        while left:
            # One that raises drops ``parts``: the inner reader's ``ArchiveSource``
            # seeks back to where the read started before the next one.
            part = self._view.read(left)
            if not part:
                break
            parts.append(part)
            if left > 0:
                left -= len(part)
        return b"".join(parts)

    @override
    def close(self) -> None:
        self._view = None
        super().close()


def _view_of_taken(data: BinaryIO) -> BinaryIO:
    """Internal (``ReaderContext.open_nested``): ``data``, or a seekable view of the
    same bytes when ``data`` is what :meth:`ForwardStream.take` returned last, nothing
    has read it yet, and its stream reads a seekable source (``_view_fn``). The view
    takes ``data``'s place, which refuses reads from then on, so the inner archive's
    reader can go back (``TarReader``'s salvage confirmations) while the public
    ``take()`` stream stays forward-only.

    The view reads the source at its own position, so the walk's offset does not move
    while it is read: the walk resumes after the bytes as after any ``take()``
    (``_end_take``). When the source ends inside them, the view holds those there
    are, so that a cut archive is read, and salvaged, as a whole one is: the caller
    raises for the cut once the inner archive is read (``_TakenView.check_whole``)."""
    if not isinstance(data, _TakenBytes) or data.ended:
        return data
    forward = data._forward
    view_fn = forward._view_fn
    if view_fn is None or forward._taken is not data or forward._offset != data.start:
        return data
    found = view_fn(data.start, data.end - data.start)
    if found is None:
        return data
    data.ended = True
    view, held = found
    taken = forward._taken = _TakenView(view, data.start, data.end, held, data.watch)
    return cast(BinaryIO, taken)


def _check_declared(
    declared: object, call: str = "check_decoder_memory", *, codec: bool = False
) -> None:
    """Refuse a count given to ``call``, a :class:`CodecCall` method with ``codec``,
    that is not an ``int`` of 0 or more."""
    if isinstance(declared, bool) or not isinstance(declared, int) or declared < 0:
        message = f"{call}() takes an int of 0 or more, not {declared!r}"
        raise codec_plugin_error(message) if codec else PluginError(message)


class SpanningCheck(Protocol):
    """A check over the data of several members that the reader runs itself, such as
    a makeself payload's digest, which covers every file of the TAR inside it.
    :meth:`ReaderContext.spanning_check` gives one.

    Call :meth:`cover` on each member the check covers before yielding it, then
    :meth:`passed` or :meth:`failed` once the check ran, or :meth:`did_not_run` when it
    cannot run. Until it passes, each file it proves has ``verifiable`` ``CHECKSUM``, as
    for a member whose own checksum is stored; a pass raises those files' ``verified``
    to ``CHECKSUM``, read or not, and a failure makes every covered file a failure of
    ``verify_all()``. A walk that stops before the check runs leaves the covered files
    as failures of ``verify_all()`` too.
    """

    def cover(self, member: ArchiveMember, *, proves_data: bool = True) -> None:
        """Count ``member`` as covered, if it is a file: other members have no data.

        ``proves_data=False`` is for a check over bytes the member's data is decoded
        from by a key no check confirmed (an encrypted payload's digest over its
        ciphertext): a failure still makes the member a failure of ``verify_all()``,
        but a pass does not check its data, so it neither sets nor raises the
        member's level."""
        ...

    def passed(self) -> None:
        """The check matched: every covered file it proves is checked."""
        ...

    def failed(self, message: str) -> CorruptionError:
        """The check did not match. Returns the error for the reader to raise; every
        later ``verify_all()`` returns each covered file with it."""
        ...

    def did_not_run(self, cause: BaseException | None) -> None:
        """The check could not run (``cause`` says why: a limit, a codec the policy
        refuses), so nothing proves the covered files: every later ``verify_all()``
        returns each one that has not reached ``CHECKSUM`` another way."""
        ...


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _while_open(
    method: Callable[Concatenate[ReaderContext, _P], _R],
) -> Callable[Concatenate[ReaderContext, _P], _R]:
    """Refuse a :class:`ReaderContext` call once its reader is torn down: the call would
    use what the reader gave back (its decoders, its limits, its diagnostics)."""
    name = f"ReaderContext.{getattr(method, '__name__', 'call')}()"

    @functools.wraps(method)
    def checked(self: ReaderContext, /, *args: _P.args, **kwargs: _P.kwargs) -> _R:
        closed = self._closed
        if closed is not None and closed():
            raise closed_reader_error(name)
        return method(self, *args, **kwargs)

    return checked


class ReaderContext:
    """What an open archive needs from archivey. archivey builds it.

    Once the reader is torn down, a call that does work raises
    ``ArchiveyUsageError``. ``close()`` closes the reader's member streams, and
    teardown waits for work already running on them; until teardown ends (the
    plugin's own ``close()`` included) the context stays usable. The helpers that
    only compute (``normalize_name``, ``decode_name``, ``options``...) always
    answer."""

    # What :meth:`check_compression_allowed` asks after the policy: raises when the
    # library the method decodes with cannot be used. Internal, set by the adapter.
    _check_codec_library: Callable[[CompressionAlgorithm], None] | None = None
    # What :meth:`decompress_block` calls. Internal, set by the adapter.
    _decompress_block: (
        Callable[
            [bytes, CompressionAlgorithm | StreamFormat, int, bool],
            bytes,
        ]
        | None
    ) = None
    # ``_spanning_check(key)`` is what :meth:`spanning_check` calls. Internal, set by
    # the adapter.
    _spanning_check: Callable[[Hashable], SpanningCheck] | None = None
    # What :meth:`register_spanning_pass` calls. Internal, set by the adapter.
    _spanning_pass: Callable[[Callable[[], None]], None] | None = None
    # Raises the closed error when the reader was closed while a spanning pass runs: the
    # ``check_open`` :meth:`register_spanning_pass` hands its ``run``. Internal, set by
    # the adapter.
    _checkpoint: Callable[[], None] | None = None
    # What the reader draws decoded bytes from on its nest's account, for a built-in
    # reader that decodes past members itself (CAB's folder skip). Internal, set by
    # the adapter; not for plugins.
    _nest: NestDraws | None = None
    # ``_count_decoded(n)`` adds ``n`` bytes ``skip_decoded`` decodes to the reader's
    # measurement counter (``io_stats().bytes_decompressed``); ``None`` when
    # measurement is off. Internal, set by the adapter; not for plugins.
    _count_decoded: Callable[[int], None] | None = None
    # What :meth:`charge_listing_decoded` calls; ``None`` when ``max_decoded_bytes`` is
    # ``None``. Internal, set by the adapter.
    _listing_draw: Callable[[int], None] | None = None
    # ``_salvage(stream)`` gives the salvage search of the layer ``stream`` reads
    # (``internal.salvage.WalkSalvage``), or ``None`` when the reader does not
    # salvage or reads that layer forward only. Internal, set by the adapter; not
    # for plugins.
    _salvage: Callable[[ForwardStream], WalkSalvage | None] | None = None
    # What :meth:`read_tail` calls. Internal, set by the adapter of a sequential reader.
    _read_tail: Callable[[int], bytes | None] | None = None
    # What :meth:`charge_retained_metadata` calls. Internal, set by the adapter.
    _keep_metadata: Callable[[int, str], None] | None = None
    # What :meth:`charge_retained_metadata` has counted in a context archivey did not
    # build.
    _kept_alone: int = 0
    # Whether the reader is torn down (closed, and no work left running): its
    # calls then raise (``_while_open``). Internal, set by the adapter; ``None`` in a
    # context archivey did not build.
    _closed: Callable[[], bool] | None = None

    def __init__(
        self,
        *,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        decompress: Callable[
            [
                BinaryIO,
                CompressionAlgorithm | StreamFormat,
                int | None,
                bytes | None,
                bool,
            ],
            BinaryIO,
        ],
        report: Callable[
            [DiagnosticCode, str, DiagnosticContext, ArchiveMember | None], None
        ],
        link_target_unavailable: Callable[[ArchiveMember, str, str, bool], None],
        hold: Callable[[ArchiveMember, str | None], None],
        charge_metadata: Callable[[int, str], None],
        open_nested: Callable[[BinaryIO, ArchiveFormat], Iterator[MemberSpan]]
        | None = None,
        usage: ResourceUsageRecorder | None = None,
        charge_key_derivation: Callable[[int], None] | None = None,
    ) -> None:
        # Decodes stored paths that are not UTF-8. A built-in reader that decodes its
        # names itself (ISO) uses it directly.
        self._names = NameFallback(encoding)
        # What the last :meth:`inflate` left for a block that continues it, and the
        # object that stands for its chain of blocks (:meth:`_block_chain`).
        self._last_inflated: tuple[bytes, object] | None = None
        self._charge_key_derivation = charge_key_derivation
        # The open reader's resource-usage recorder, for a built-in reader that checks
        # a declared allocation itself (``check_decoder_memory``), or that calls a
        # package itself (SquashFS's lz4) and records it for
        # ``ArchiveReader.backends_used``. Not part of the plugin interface.
        self._usage = usage
        self._archive_name = archive_name
        self._config = config
        self._decompress = decompress
        self._report = report
        self._link_target_unavailable = link_target_unavailable
        self._hold = hold
        self._charge_metadata = charge_metadata
        self._open_nested = open_nested
        from archivey.internal.kernels import KernelLease

        # The kernel objects ``speedup()`` handed out, given back at close. Not a
        # class annotation: the kernels module imports this one, so the name would not
        # resolve for ``typing.get_type_hints``. Made here, not on first use: two
        # threads asking at once would each make one, and what the lost one tracked
        # would never be given back.
        self._kernel_lease = KernelLease()

    @property
    def encoding(self) -> str | None:
        """The caller's fallback encoding for names that declare none and are not
        valid UTF-8 (``ArchiveyConfig.fallback_encoding``), or ``None``. ``None`` too
        when the caller asked for a guess (``"auto"``): there is no codec to name, and
        :meth:`decode_name_and_encoding` makes the guess."""
        return self._names.codec

    @property
    def archive_name(self) -> str | None:
        """The archive's name, for messages."""
        return self._archive_name

    @property
    def config(self) -> ArchiveyConfig:
        """The caller's configuration. A reader that parses a large index itself can
        bound it by ``config.listing_limits``; archivey applies those limits to the
        members it is handed in any case."""
        return self._config

    def options(self, cls: type[OptionsT]) -> OptionsT:
        """The caller's ``cls`` object from ``config.format_options``, or ``cls()``
        when the caller passed none: a format's own settings, such as
        :class:`~archivey.config.RarOptions`."""
        from archivey.internal.config import format_options_of

        return format_options_of(self._config, cls)

    @_while_open
    def report(
        self,
        code: DiagnosticCode,
        message: str,
        details: DiagnosticContext,
        *,
        member: ArchiveMember | None = None,
    ) -> None:
        """Report something the caller should know that does not stop the read.

        ``code`` is one of archivey's own codes, and ``details`` the context type that
        code takes (``MemberTimestampContext`` for ``MEMBER_TIMESTAMP_INVALID``); a
        mismatch raises ``PluginError``. Leave ``archive_name`` and
        ``member_id`` in ``details`` unset: archivey fills them in. With ``member``,
        the report is attached to that member as well: pass the member being listed,
        before it is yielded, or the member being opened.

        A report on a member being listed is held until the member is yielded, and
        sent then: archivey sets the ``member_name`` of ``details`` to the name the
        member is listed by, normalized, so a reader reports with the name as the
        archive stores it. The ``message`` is sent as written, stored name and all:
        callers match a report to a member by ``member_name``. The caller's
        ``DiagnosticPolicy`` applies when the report is sent, so a code it raises on
        raises then, from the listing. A report on a member that is never yielded is
        sent when the walk ends, under the reader's name and with no member id (or at
        close, for a sequential walk's first step taken at open and never listed); it
        raises only from a walk that reached its end, and is recorded without raising
        when the walk was stopped part-way, ended by an error, or never listed. In a
        walk archivey starts over to reach member data, a report names the member as
        listed.

        For ``SYMLINK_TARGET_UNAVAILABLE`` use :meth:`link_target_unavailable`.
        """
        self._report(code, message, details, member)

    @_while_open
    def link_target_unavailable(
        self,
        member: ArchiveMember,
        *,
        reason: str,
        message: str,
        target_in_archive: bool,
    ) -> None:
        """Report a symlink whose target the reader could not read, and leave
        ``link_target`` unset.

        ``target_in_archive`` says whether the archive does hold a target the reader
        could not reach (damaged, cut short), rather than recording none. Extraction
        fails such a member instead of skipping it as a link with no target.
        """
        self._link_target_unavailable(member, reason, message, target_in_archive)

    @_while_open
    def hold(
        self,
        member: ArchiveMember,
        *,
        reason: str | None = None,
    ) -> None:
        """Count a member the reader holds back to yield later, as if it were listed.

        A reader that must see more of the archive before it can yield a member
        (a CPIO hard link whose data comes with a later link) keeps it in memory
        meanwhile, where the listing's limits do not see it. ``hold()`` counts it
        now, against the same ``max_members`` and ``max_metadata_bytes`` as the
        members already listed, and raises ``ResourceLimitError`` when it would cross
        either. ``reason`` names what the held members are, for that error ("CPIO
        hard links waiting for their data").

        Call it from ``walk()`` or ``iter_members()``, as the members are listed.
        The charge is on that member object: yielding the same object takes it off
        before archivey counts it as listed, so it is counted once. Yield a copy
        instead and both count until the walk ends. A member never yielded stays
        counted until the walk ends. In a walk archivey starts over to reach a
        member's data again, every member was counted when listed, and ``hold()``
        does nothing. A call from anywhere else (at open, in ``open_member``), or for
        a member held already, raises ``PluginError``.
        """
        self._hold(member, reason)

    @_while_open
    def charge_metadata(self, nbytes: int, *, what: str) -> None:
        """Count ``nbytes`` the walk keeps in memory beyond its members, a long-name
        table or a package header say, against ``max_metadata_bytes``.

        The bytes count with the members already listed, and ``ResourceLimitError``
        is raised when they would cross the limit, so call it before reading them,
        with the size the archive declares. ``what`` names them, for that error
        ("the long-name table"). The charge lasts until the walk ends. A name read
        only to put on the member it yields needs no charge, since archivey charges
        the member; a table kept to look names up in is charged, though its entries
        become names.

        Call it from ``walk()`` or ``iter_members()``, as :meth:`hold` is called. In
        a walk archivey starts over to reach a member's data, the bytes were counted
        when listed, and it does nothing. A call from anywhere else (at open, in
        ``open_member``) raises ``PluginError``. For a table the reader keeps
        for as long as it is open, call :meth:`charge_retained_metadata` instead.
        """
        self._charge_metadata(nbytes, what)

    @_while_open
    def charge_key_derivation(self, rounds: int) -> None:
        """Count ``rounds`` of key derivation the archive asks for (PBKDF2 iterations,
        the rounds of an SHA-256 chain) against
        ``DecoderLimits.max_key_derivation_rounds``.

        Call it in a :class:`NeedsPassword` check, before each derivation whose result
        the reader has not kept from an earlier one, with the count the archive
        declares. The rounds add up for the whole archive, with every other
        derivation archivey runs for it, and ``ResourceLimitError`` is raised before
        the work when the total would pass the limit; the total is then unchanged.
        ``rounds`` is an ``int`` of 0 or more (0 for a mode with no iterations).
        """
        if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 0:
            raise PluginError(
                f"charge_key_derivation() takes an int of 0 or more, not {rounds!r}"
            )
        if self._charge_key_derivation is None:
            raise ArchiveyUsageError(
                "charge_key_derivation() is for a reader that archivey opened"
            )
        self._charge_key_derivation(rounds)

    @_while_open
    def open_nested(
        self,
        data: BinaryIO | io.RawIOBase,
        format: ArchiveFormat,
        *,
        under: str | None = None,
        keep_out: Iterable[str] = (),
    ) -> Iterator[MemberSpan]:
        """Read ``data``, an archive stored inside this one, as members of this one.

        ``data`` is the inner archive's bytes, read forward, usually a
        :meth:`ForwardStream.take` of the member that holds them; ``format`` is the
        inner archive's, such as ``ArchiveFormat(ContainerFormat.TAR,
        StreamFormat.XZ)`` for a ``.deb``'s ``data.tar.xz``. archivey reads it with its
        own reader for that format, in one forward pass, and yields one
        :class:`MemberSpan` per inner member, with the decoded data as
        :attr:`MemberSpan.data` (``None`` for a member with no data). The inner reader
        works for this archive: what it reports goes into this archive's diagnostics,
        under the caller's ``DiagnosticPolicy``, and its errors raise from the walk.
        It shares this archive's limits rather than getting its own: what it keeps
        counts toward the same ``max_metadata_bytes``, what it decodes during this
        archive's listing counts toward the same ``max_decoded_bytes``, its decoders
        get the ``max_decoder_memory`` this archive's decoders left, and its
        ``max_ratio`` is to the compressed size of the archive the caller opened. It
        reads names with the caller's ``ArchiveyConfig.fallback_encoding`` when this
        format's handler sets ``uses_encoding``, and otherwise as if none was given.

        Yield every span, in order, from :meth:`SequentialReader.walk` before taking
        the next one: the inner reader numbers its members as the outer listing will,
        so its reports name the right member. The walk may change a span's member
        before yielding it: rename it, under a prefix say (and the ``link_target`` of
        a hard link with it; archivey normalizes both), or add
        ``MemberSpan.digests``. Stop early by closing the iterator; one left open is
        closed when Python collects it, and at the latest when the archive is closed.

        An :class:`IndexedReader` calls it from :meth:`IndexedReader.iter_members` the
        same way, and yields a :class:`MemberRecord` of each span's member at once, in
        order, with a locator of its own that finds the inner archive again; it
        leaves the span's ``data`` unread. To open such a member,
        :meth:`IndexedReader.open_member` calls it again over the same inner archive's
        bytes and format, and the iterator then yields one span, the member being
        opened: return its ``data`` in :class:`MemberData`. archivey reads the inner
        archive forward to the member, without reporting again what the listing
        reported, and carries on from there when the next member opened is further
        on in the same inner archive, so a pass over the members in order reads each
        inner archive once.

        A reader that joins several trees into one listing names the borders between
        them, which extraction cannot know, and archivey checks each inner member
        against them before the span is yielded, raising ``CorruptionError`` for one
        that crosses a border:

        - ``under="Payload/"`` lists the inner members under that folder: archivey
          renames each one (``.`` becomes the folder itself) and a hard link's
          ``link_target`` with it, and refuses one whose name or hard-link target
          extracts outside the folder under any policy or filter (``Payload/../Bom``).
        - ``keep_out=("DEBIAN/",)`` names folders of the listing no inner member may
          reach: by its name under any spelling extraction or a filesystem makes one
          with the folder (``debian/x``, ``usr\\..\\DEBIAN/x``, ``DEBIAN./x``), by a
          hard link, or through the inner archive's own symlinks (``d -> .`` then
          ``d/DEBIAN/control``, or a symlink whose target lands there).

        With either, a member under a symlink of the inner archive is refused, and so
        is a symlink at the path of a directory or of another symlink: where such a
        member lands depends on the members a caller extracts. Following the inner
        archive's symlinks costs one step per path segment against
        ``ListingLimits.max_members``. Folders are relative to the listing's root. A
        rooted one, one with ``..``, an empty one, and a ``keep_out`` that is a single
        ``str`` raise ``PluginError``.

        The caller's ``FormatPolicy`` holds as for :meth:`decompress`: a replaced
        format is read by its replacement, ``exclude_libraries`` and ``only_libraries``
        hold, and under
        ``providers={"archivey"}`` a plugin format or codec raises
        ``UnsupportedFeatureError``, and so does a format whose compression decodes with
        a :class:`~archivey.types.CompressionAlgorithm` ``exclude`` lists. ``only`` and
        the format entries of ``exclude`` check only the file the call opens, and a
        method entry holds for the inner reader's members too. A format that needs a
        seekable source (such as ZIP, RAR or 7z) raises
        ``UnsupportedFeatureError``, and so does an
        archive nested more than 8 deep (an inner reader calling ``open_nested`` in
        turn). What the inner reader attaches to a member while its data is read
        reaches the member the walk yielded. Call it from
        :meth:`SequentialReader.walk`, :meth:`IndexedReader.iter_members`, or
        :meth:`IndexedReader.open_member` for a member listed from an inner archive;
        anywhere else it raises ``PluginError``.
        """
        if self._open_nested is None:
            raise ArchiveyUsageError(
                "ReaderContext.open_nested() is not available for this reader"
            )
        from archivey.internal.nested_borders import Borders, bordered

        # Borders are checked after ``format``: a wrong one is a plugin bug, raised as
        # it is.
        spans = self._open_nested(cast(BinaryIO, data), format)
        try:
            borders = Borders(
                format, under, keep_out, self._config.listing_limits.max_members
            )
        except BaseException:
            close = getattr(spans, "close", None)
            if close is not None:
                close()
            raise
        return bordered(spans, borders) if borders.active else spans

    @_while_open
    def read_nested(self, span: MemberSpan) -> tuple[bytes, MemberSpan]:
        """Read the data of ``span``, a span :meth:`open_nested` yielded, whole, as a
        ``.deb`` reader reads its ``control`` file to fill the archive info.

        Returns the bytes and the same span with its data served from them, to yield
        in place of ``span``. The inner reader counted the bytes toward
        ``max_decoded_bytes`` as it decoded them, and the returned span's data does
        not count them again, as a stream of the same bytes would. Charge what the
        walk keeps of them with :meth:`charge_metadata` before the call, since the
        call reads them all. A span with no data gives ``b""``.

        Call it before yielding ``span``, on its data as :meth:`open_nested` gave it,
        before anything reads it: what was read already is not returned. A span whose
        data :meth:`open_nested` did not make raises ``PluginError``.
        """
        from archivey.internal.format_adapter import read_nested

        return read_nested(span)

    @overload
    def speedup(self, name: Literal["crc16_arc"]) -> Crc16 | None: ...
    @overload
    def speedup(self, name: Literal["crc32c"]) -> Crc32c | None: ...
    @overload
    def speedup(
        self, name: Literal["adc", "lzfse", "lzo1x", "lzvn", "snappy"]
    ) -> BlockDecompress | None: ...
    @overload
    def speedup(self, name: Literal["brotli"]) -> BrotliFactory | None: ...
    @overload
    def speedup(self, name: Literal["lzh"]) -> LzhFactory | None: ...
    @overload
    def speedup(self, name: Literal["lzw"]) -> LzwFactory | None: ...
    @overload
    def speedup(self, name: Literal["lzx"]) -> LzxFactory | None: ...
    @overload
    def speedup(self, name: Literal["zip_legacy"]) -> ZipLegacyFactory | None: ...
    @overload
    def speedup(self, name: SpeedupName) -> object | None: ...
    def speedup(self, name: SpeedupName) -> object | None:
        """archivey-speedups' fast decoder ``name``, or ``None`` when it can't run here, so
        the reader falls back to a Python decoder of its own with the same interface::

            crc = context.speedup("crc16_arc") or my_crc16

        ``None`` when archivey-speedups is not installed, too old for this speedup, or
        excluded by the caller's library policy, and, for a decoder (every name but the
        ``"crc16_arc"`` and ``"crc32c"`` checksums, which run in this process under
        every setting), under ``ProcessIsolation.NATIVE_DECODERS`` when no decoder child
        can run it. The names and their interfaces are in :mod:`archivey.speedups`.
        archivey gives back the decoder child of every object made from the result when
        the reader closes. Another name raises ``PluginError``."""
        # Checked here, not by ``_while_open``: the decorator would hide the
        # overloads' signatures.
        closed = self._closed
        if closed is not None and closed():
            raise closed_reader_error("ReaderContext.speedup()")
        from archivey.internal import kernels
        from archivey.internal.config import ProcessIsolation

        config = self._config
        return kernels.for_plugin(
            name,
            config.formats._libraries_off,
            isolated=config.process_isolation is ProcessIsolation.NATIVE_DECODERS,
            lease=self._kernel_lease,
        )

    def _release_kernels(self) -> None:
        """Give back the decoder children of the kernel objects :meth:`speedup` handed
        out. The adapter calls it when the reader closes."""
        self._kernel_lease.release()

    @_while_open
    def require_library(self, name: str, *, purpose: str) -> None:
        """Check that the package imported as ``name`` can be used, before the reader
        imports it for a feature some archives need (``"cryptography"`` for an
        encrypted payload).

        Raises :class:`~archivey.PackageNotInstalledError` when the package is not
        installed, or when the caller's ``FormatPolicy`` turns it off
        (``exclude_libraries=``, ``only_libraries=``); then it is not imported.
        ``purpose`` says what the archive needs it for, in the error's message ("AES
        decryption"). The install hint is archivey's own for ``cryptography`` and
        ``install <name>`` for any other package. Name the module the reader imports
        (``"cryptography.hazmat.primitives.ciphers"``), so that a package that installed
        only in part is refused here too; a sub-module gets its package's hint. When
        the package can be used, its top-level name is recorded in
        ``ArchiveReader.backends_used`` with ``purpose``, and the reader imports it
        itself. A format that cannot work at all without a package names it
        in ``FormatHandler.requires`` instead.
        """
        from archivey.internal.excluded_libraries import library_missing

        if not isinstance(name, str):
            raise PluginError(
                "require_library() takes a module's import name as a str, not "
                + type(name).__name__
            )
        if not _IMPORT_NAME.fullmatch(name):
            raise PluginError(
                f"require_library() takes a module's import name, not {quoted(name)}"
            )
        missing = library_missing(name, purpose, self._config.formats._libraries_off)
        if missing is not None:
            missing.archive_name = self._archive_name
            raise missing
        if self._usage is not None:
            # A sub-module (the one the reader imports) is recorded as its package.
            self._usage.note_backend("library", name.partition(".")[0], purpose)

    @_while_open
    def spanning_check(self, key: Hashable) -> SpanningCheck:
        """A check over the data of several members that the reader runs itself (a
        payload's digest that covers every file in the payload). ``key`` names the
        check within the archive (``("payload", 2)``): a walk archivey starts over
        asks for the same key, and the outcome of the last walk stands.

        Call it from ``walk()`` or ``iter_members()`` before yielding the first
        member it covers. See :class:`SpanningCheck` for what each call does. A
        context archivey did not build raises ``ArchiveyUsageError``.
        """
        new_check = self._spanning_check
        if new_check is None:
            raise ArchiveyUsageError(
                "spanning_check() is for a reader that archivey opened"
            )
        return new_check(key)

    @_while_open
    def register_spanning_pass(self, run: Callable[[Callable[[], None]], None]) -> bool:
        """Register ``run``, a check over several members whose bytes no member read
        reaches (a disk image's per-partition checksums, which cover filesystem
        metadata and free space too). Call it once, at open.

        ``verify_all()`` calls ``run(check_open)`` after it has read the members, at
        every ``verify_all()`` call. ``run`` decodes what it needs itself and reports
        through its :meth:`spanning_check` checks (``passed`` or ``failed``, whose
        error ``verify_all()`` gives every covered file). The plugin keeps the
        results, so a second call decodes nothing. ``check_open()`` raises archivey's
        closed-archive error once the reader is closed: call it between the bounded
        reads the pass makes, so that ``close()`` stops the pass within one of them.

        Returns whether the pass was registered: ``False`` in a context archivey did
        not build, where nothing runs ``verify_all()`` and :meth:`spanning_check`
        raises, so a reader then makes no checks.
        """
        register = self._spanning_pass
        if register is None:
            return False
        check_open = self._checkpoint
        assert check_open is not None
        register(functools.partial(run, check_open))
        return True

    @_while_open
    def charge_retained_metadata(self, nbytes: int, *, what: str) -> None:
        """Count ``nbytes`` the reader keeps for as long as it is open (a block map or
        a filesystem tree its member reads need) against ``max_metadata_bytes``.

        The bytes count with what the listing holds and, for an archive read inside
        another, with what the outer levels hold, and ``ResourceLimitError`` is raised
        when they would cross the limit: call it before allocating them. ``what``
        names them, for that error. Unlike :meth:`charge_metadata`, the charge lasts
        until the reader closes, and the call is allowed at any time (at open, in a
        walk, in a member read). In a context archivey did not build, the kept bytes
        are bounded alone. ``nbytes`` is an ``int`` of 0 or more.
        """
        _check_declared(nbytes, "charge_retained_metadata")
        keep = self._keep_metadata
        if keep is not None:
            keep(nbytes, what)
            return
        from archivey.internal.listing_limits import metadata_limit_error

        kept = self._kept_alone + nbytes
        budget = self._config.listing_limits.max_metadata_bytes
        if budget is not None and kept > budget:
            raise metadata_limit_error(
                budget,
                f"{what} and what was kept before it hold {kept} bytes",
                owner=None,
            )
        self._kept_alone = kept

    @_while_open
    def charge_listing_decoded(self, nbytes: int) -> None:
        """Count ``nbytes`` the reader decodes to list the archive (a compressed
        catalog block) toward ``ListingLimits.max_decoded_bytes``, raising
        ``ResourceLimitError`` past it. Call it before decoding them, or right after,
        with the length they had, when the archive does not store their decoded size.
        Then cap the decode yourself (``max_size`` of :meth:`decompress_block`) at the
        most the format allows, since nothing is counted until it is done.

        The reader charges its listing work, whatever decodes it: its own code, a
        :meth:`speedup`, :meth:`decompress` or :meth:`decompress_block`, none of
        which draws this budget itself. A member stream's bytes are not charged here.

        Only bytes decoded while archivey opens or lists the archive count, those of
        the open with the first listing: during a member
        read the call does nothing, since the member's own limits hold there, and so
        it does in a context archivey did not build. ``nbytes`` is an ``int`` of 0 or
        more.
        """
        _check_declared(nbytes, "charge_listing_decoded")
        draw = self._listing_draw
        if draw is not None:
            draw(nbytes)

    @_while_open
    def read_tail(self, n: int) -> bytes | None:
        """The last ``n`` bytes of the archive, or all of it when it is shorter, for a
        :class:`SequentialReader` that must know at its open how the file ends: what
        it lists may cost more than the first header tells. The walk's stream does
        not move.

        ``None`` where the end cannot be reached cheaply: a pipe, a stream whose size
        is not known, one whose seeks decode, and an archive inside a compression
        stream. So a reader must do without it. An indexed reader gets ``None`` too:
        it has its :class:`ReaderSource`. ``n`` is an ``int`` of 0 or more.
        """
        _check_declared(n, "read_tail")
        read = self._read_tail
        return None if read is None else read(n)

    @_while_open
    def check_archive_ratio(
        self, total: int, *, archive_size: int | None, what: str
    ) -> None:
        """Refuse, with ``ResourceLimitError``, ``total`` bytes the reader has
        decoded past what the archive's own data accounts for: more than
        ``DecoderLimits.max_ratio`` times ``archive_size``, once ``total`` passes
        ``ratio_activation_threshold``. The refusal stops an extraction, as archivey's
        own archive-wide ratio does.

        For work the reader repeats by its own choice (a cached block decoded again for
        each member that needs it, a checksum pass), which no member's limits see. The
        check is stateless: the reader keeps one running ``total`` for that work and
        calls this each time it grows. ``what`` says what ``total`` counts, for the
        message ("blocks decoded again"). ``archive_size`` is the length of the bytes
        ``total`` was decoded from, ``None`` when unknown; with ``None`` or 0 the
        ratio is not checked, as archivey's own ratio is not on a source of no known
        length.
        """
        _check_declared(total, "check_archive_ratio")
        from archivey.internal.bomb_tracker import refuse_past_archive_ratio

        nest = self._nest
        refuse_past_archive_ratio(
            total,
            limits=self._config.decoder_limits,
            static_size=archive_size,
            consumed=None,
            counted=what,
            owner=None if nest is None else nest.refusal_stamp,
        )

    @_while_open
    def check_decoder_memory(
        self, declared: int, *, what: str, counted_from: str | None = None
    ) -> None:
        """Refuse a decoder allocation the archive declares (an LZX window, a
        dictionary size) above ``DecoderLimits.max_decoder_memory``, with
        ``ResourceLimitError``.

        Call it with the number of bytes the header asks for, before the decoder that
        allocates them is made. ``what`` names the field for the message ("folder 2's
        LZX window"). When ``declared`` is a count worked out from header values, not
        one value a header holds, ``counted_from`` names those values ("twice the
        4096-byte size the header declares"), and the message says the count is
        counted from them. The declaration is noted in the reader's resource usage
        before the comparison, so a refused one is noted at its full size.
        ``declared`` is an ``int`` of 0 or more.
        """
        from archivey.internal.config import check_decoder_memory

        _check_declared(declared)
        check_decoder_memory(
            declared,
            limits=self._config.decoder_limits,
            what=what,
            counted_from=counted_from,
            usage=self._usage,
        )

    def metadata_limit_error(self, detail: str) -> ResourceLimitError:
        """The error to raise when bytes the reader keeps for as long as it is open
        (block tables it reads on first use and keeps) pass
        ``ListingLimits.max_metadata_bytes``.

        A reader that keeps a table for as long as it is open should charge it with
        :meth:`charge_retained_metadata`. A reader that keeps its own total instead
        compares it with ``config.listing_limits`` and raises this once the total
        passes; ``detail`` says what the reader keeps and where it stopped. The error
        is archivey's own listing-limit refusal, so a caller treats it as when a
        listing passes the limit. A call when ``max_metadata_bytes`` is ``None``
        raises ``PluginError``.
        """
        from archivey.internal.listing_limits import metadata_limit_error

        max_meta = self._config.listing_limits.max_metadata_bytes
        if max_meta is None:
            raise PluginError(
                "metadata_limit_error() with no max_metadata_bytes limit set"
            )
        nest = self._nest
        return metadata_limit_error(
            max_meta, detail, owner=None if nest is None else nest.refusal_stamp
        )

    @_while_open
    def skip_decoded(self, read: Callable[[int], bytes], n: int) -> int:
        """Decode and drop ``n`` bytes through ``read``, drawing them from the decoded
        bytes the nested archives may produce (``max_nest_decoded_bytes``). Returns
        the bytes skipped: ``n``, or fewer when ``read`` returns ``b""`` first.

        For bytes the reader decodes outside a member stream: the start of a solid
        folder, decoded to reach a member that begins inside it. A member stream's
        bytes are drawn already. ``read(k)`` returns up to ``k`` decoded bytes. When
        the bytes left under the cap are fewer than ``n``, a read asks for one byte
        past them, and the draw of that read raises ``ResourceLimitError``. ``n`` is an
        ``int`` of 0 or more.
        """
        if isinstance(n, bool) or not isinstance(n, int) or n < 0:
            raise PluginError(f"skip_decoded() takes an int of 0 or more, not {n!r}")
        nest = self._nest
        skipped = 0
        while skipped < n:
            want = n - skipped
            if nest is not None:
                want = nest._read_cap(min(want, nest._step()))
            got = len(read(want))
            if not got:
                break
            if nest is not None:
                nest._draw_bytes(got)
            if self._count_decoded is not None:
                self._count_decoded(got)
            skipped += got
        return skipped

    @_while_open
    def mark_checked(self, member: ArchiveMember) -> None:
        """Say, while listing, that a read of ``member`` to its end checks every byte,
        though ``member.hashes`` holds no checksum: the reader checks a checksum per
        block itself, returns a stream with :attr:`MemberData.checked`, or gives a
        checksum of its own kind in :attr:`MemberData.digests`. Its
        ``verifiable`` is then ``CHECKSUM`` from the listing on.

        Call it before yielding the member. A member with a checksum in ``hashes``
        needs no call, and neither does one a :class:`SequentialReader` yields with a
        checksum in :attr:`MemberSpan.digests` or with :attr:`MemberSpan.checked`: the
        listing has the span.
        """
        member._listing_checksum = True

    def normalize_name(self, name: str, member_type: MemberType) -> str:
        """The name archivey gives a member: ``./a//b`` becomes ``a/b``, and a
        directory's name ends in ``/``.

        archivey normalizes every name a reader yields, and every hard link's
        ``link_target``, so a reader yields names as the archive stores them. It
        calls this only to match a name from elsewhere in the archive with the name
        a member is listed by: a checksum list that names files, say. Match names that
        are not UTF-8 by their stored bytes (``raw_name``), decoded the same way on both
        sides: with ``fallback_encoding="auto"`` a member's ``name`` is a guess.
        """
        return normalize_member_name(name, member_type, backslash_is_separator=False)

    @_while_open
    def set_unix_time(
        self,
        member: ArchiveMember,
        field: TimeField,
        seconds: int,
        *,
        nanoseconds: int = 0,
        source: str,
    ) -> None:
        """Set ``member``'s ``field`` to the UTC time ``seconds`` after the Unix
        epoch, before it or after it, plus ``nanoseconds`` (to the microsecond).

        A time past what a ``datetime`` holds (the years 1 to 9999) leaves the field
        unset, and is reported as ``MEMBER_TIMESTAMP_INVALID`` on the member, as a
        built-in format reports it; ``source`` names the stored field's kind for that
        report (``"cpio"``, ``"ar"``). ``nanoseconds`` outside 0 to 999 999 999 are
        reported the same way. Call it while the member is being listed or opened.
        """
        if not 0 <= nanoseconds < 1_000_000_000:
            self._report_bad_time(
                member, field, source, f"{seconds} s + {nanoseconds} ns"
            )
            return
        stamp = unix_to_datetime(seconds)
        if stamp is None:
            self._report_bad_time(member, field, source, str(seconds))
            return
        # Whole seconds, so the microseconds are 0 and adding them cannot overflow.
        setattr(member, field, stamp.replace(microsecond=nanoseconds // 1000))

    @_while_open
    def set_dos_time(
        self, member: ArchiveMember, field: TimeField, stamp: int, *, source: str
    ) -> None:
        """Set ``member``'s ``field`` from a DOS date and time word: the date in the
        high 16 bits and the time in the low 16, as RAR stores it (a format that
        stores the two apart joins them, ``date << 16 | time``). The result is the
        local time the word records, without a time zone, as ZIP gives it.

        Zero means no time and leaves the field unset. Any other word that names no
        real time (month 13, 25 o'clock) leaves it unset too and is reported as
        ``MEMBER_TIMESTAMP_INVALID``, as :meth:`set_unix_time` reports.
        """
        value = dos_to_datetime(stamp)
        if value is None:
            if stamp:
                self._report_bad_time(member, field, source, f"0x{stamp:08x}")
            return
        setattr(member, field, value)

    @_while_open
    def set_filetime(
        self, member: ArchiveMember, field: TimeField, ticks: int, *, source: str
    ) -> None:
        """Set ``member``'s ``field`` from a Windows FILETIME: the 100 ns ticks since
        1601, in UTC, as an unsigned 64-bit number. The result is in UTC, to the
        microsecond.

        Zero means no time and leaves the field unset. A time past what a ``datetime``
        holds, or a negative number, leaves it unset too and is reported as
        ``MEMBER_TIMESTAMP_INVALID``, as :meth:`set_unix_time` reports.
        """
        if ticks < 0:
            self._report_bad_time(member, field, source, repr(ticks))
            return
        value, issue = filetime_to_datetime(
            ticks, member.name, field=field, source=source
        )
        if issue is not None:
            self._report_bad_time(member, field, source, issue.value_repr)
        elif value is not None:
            setattr(member, field, value)

    def _report_bad_time(
        self, member: ArchiveMember, field: TimeField, source: str, value_repr: str
    ) -> None:
        self.report(
            DiagnosticCode.MEMBER_TIMESTAMP_INVALID,
            f"Invalid {source} time for {quoted(member.name)}: {value_repr}; "
            f"{field} is left unset",
            MemberTimestampContext(
                member_name=member.name,
                field=field,
                source=source,
                value_repr=value_repr,
            ),
            member=member,
        )

    def decode_name(self, raw: bytes) -> str:
        """Decode stored text that is not a path (a comment, a user or group name) the
        way built-in formats do.

        Valid UTF-8 wins. Other bytes decode with the caller's fallback encoding
        (:attr:`encoding`) when there is one, else as UTF-8 with ``surrogateescape``, so
        no byte is lost. For a member's name or a link's target, use
        :meth:`decode_name_and_encoding`: it also guesses, when the caller asked for
        that, and returns the codec to set as the member's ``name_encoding``.
        """
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        known = self._names.decode_text(raw)
        if known is not None:
            return known[0]
        return raw.decode("utf-8", errors="surrogateescape")

    def decode_name_and_encoding(self, raw: bytes) -> tuple[str, str | None]:
        """Decode a member's name or a link's target, and say which codec decoded it:
        ``None`` for valid UTF-8, else the caller's fallback encoding when it decodes
        ``raw``, else ``"surrogateescape"``. Set the codec of a member's name as its
        :attr:`~archivey.ArchiveMember.name_encoding`, which archivey reports as
        ``MEMBER_NAME_FALLBACK_ENCODING`` when it is not ``None``.

        With ``fallback_encoding="auto"`` the codec is a guess from the names decoded
        so far, or ``"surrogateescape"`` while they do not settle it. So decode the
        names in the order the reader yields the members. The same bytes always get
        the same answer."""
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            self._names.note_utf8(raw, text)
            return text, None
        known = self._names.decode_path(raw)
        if known is not None:
            return known
        return raw.decode("utf-8", errors="surrogateescape"), "surrogateescape"

    @_while_open
    def decompress(
        self,
        data: BinaryIO,
        method: CompressionAlgorithm | StreamFormat,
        *,
        size: int | None = None,
        properties: bytes | None = None,
        one_stream: bool = False,
    ) -> BinaryIO:
        """Decode one member's compressed bytes with archivey's own decoders.

        ``data`` holds exactly the member's compressed bytes, usually a
        :meth:`ReaderSource.view` of them. The returned stream gives the decoded bytes;
        return it in :class:`MemberData`. It applies the caller's decoder limits,
        process isolation and accelerator settings, and translates the decoder's errors
        itself, so ``translate_exception`` never sees them.

        ``method`` is a compression method or a stream format. As a method, it is one
        of ``STORED``, ``DEFLATE`` (raw, no zlib or gzip header), ``DEFLATE64``,
        ``BZIP2``, ``ZSTD``, ``LZ4`` (frames), ``BROTLI``, ``LZMA`` (raw LZMA1;
        ``properties`` is its 5-byte properties: the ``lc``, ``lp``, ``pb`` byte and the
        dictionary size), ``LZMA2`` (raw; ``properties`` is its 1-byte dictionary
        size), ``XZ`` (``.xz`` data kept inside a member, as ZIP method 95 keeps
        it) and ``LZO`` (raw LZO1X, as SquashFS stores a block; it needs ``size``, the
        most the data may decode to). As a stream format, the data is a whole stream
        with its own framing, decoded as a file of that format is: ``ZLIB`` (deflate
        with the zlib header and Adler-32), ``GZIP``, ``XZ``, ``LZMA_ALONE``, ``LZIP``
        and the others ``StreamFormat`` names, or a registered codec's
        own name. Any other method raises ``UnsupportedFeatureError``, and one whose
        optional package is missing raises ``PackageNotInstalledError``.

        The caller's ``FormatPolicy`` holds for each member: under
        ``providers={"archivey"}`` a plugin's stream raises ``UnsupportedFeatureError``
        before the codec runs, and a package the policy turns off (``exclude_libraries``
        or ``only_libraries``) raises ``PackageNotInstalledError``. ``only`` and the
        format entries of ``exclude`` do not apply: they check only the
        file the call opens, so a member stored with ``StreamFormat.XZ`` decodes under
        ``exclude={StreamFormat.XZ}``. A :class:`~archivey.types.CompressionAlgorithm` in
        ``exclude`` does apply: ``exclude={CompressionAlgorithm.XZ}`` refuses that
        call, for ``CompressionAlgorithm.XZ`` or ``StreamFormat.XZ``, with
        ``UnsupportedFeatureError`` before the codec runs.

        Where the compressed data ends depends on the method. ``ZSTD`` and ``LZ4`` data
        is one or more frames, decoded together, and ``XZ`` data is one or more xz
        streams with their stream padding. ``BZIP2`` data is one stream, and a
        second one is damage. ``LZMA`` and ``LZMA2`` end at their end marker; raw LZMA1,
        which may have none, then ends at ``size``. For every method, bytes left after
        that end raise ``CorruptionError``. A stream format ends where its format says,
        and bytes after that end are reported as ``ARCHIVE_TRAILING_DATA``, as for a
        file of that format; under ``DiagnosticPolicy.STRICT`` that report raises.

        ``one_stream=True`` says ``data`` is one stream of a stream format and nothing
        else, as a XAR member's data is: bytes after the end raise ``CorruptionError``,
        as for a method, and ``BZIP2`` and ``LZMA_ALONE`` end at their first stream, so
        a second one is such bytes. Continuations the format itself defines (further
        xz streams and their padding, zstd and LZ4 frames) still read. It takes
        ``ZLIB``, ``BZIP2``, ``XZ``, ``LZMA_ALONE``, ``ZSTD``, ``LZ4`` and ``BROTLI``;
        any other stream format raises ``UnsupportedFeatureError``. For a method it
        changes nothing. One exception, as for a ZIP member: under rapidgzip, several
        zlib streams whose last trailer matches the Adler-32 of them all read as one
        (``dev-docs/formats/gzip.md`` §5).

        ``size`` is the decoded length when the format stores it. Raw LZMA1 may have
        no end marker and needs it then.
        """
        return self._decompress(data, method, size, properties, one_stream)

    @_while_open
    def check_compression_allowed(self, method: CompressionAlgorithm) -> None:
        """Refuse a compression method archivey would not decode here, before any
        of its data is read: one ``config.formats`` turns off (``exclude=`` lists it,
        or lists a method that decodes it) raises ``UnsupportedFeatureError``, and one
        whose library is not installed or that ``exclude_libraries=`` or
        ``only_libraries=`` turns off raises ``PackageNotInstalledError``.

        Call it at open for a method the archive declares for all its data (a
        SquashFS superblock's compressor), so that the archive is refused at open
        rather than at its first compressed block, and before decoding with your own
        code (or a :meth:`speedup`). :meth:`decompress` and :meth:`decompress_block`
        ask it themselves. In a context archivey did not build, only the policy is
        asked.

        For ``LZ4`` the library check is for a raw block (``lz4.block``), what
        :meth:`decompress_block` decodes; :meth:`decompress` checks for the LZ4 frame
        module itself when it starts decoding.
        """
        refusal = self._config.formats._codec_refusal(method)
        if refusal is not None:
            raise UnsupportedFeatureError(f"{refusal}.")
        check = self._check_codec_library
        if check is not None:
            check(method)

    @_while_open
    def decompress_block(
        self,
        data: bytes,
        method: CompressionAlgorithm | StreamFormat,
        *,
        max_size: int,
        one_stream: bool = False,
    ) -> bytes:
        """Decode one block a block format stores whole (a SquashFS block): ``data``,
        all of the block's compressed bytes, decoded to at most ``max_size`` bytes,
        which are returned.

        For a format whose container gives each block's compressed length and the most
        it decodes to, and not its exact decoded length: a SquashFS data block decodes
        to the block size, the last one of a file to less. ``method`` is a method or a
        stream format :meth:`decompress` takes, decoded as that call decodes it (a
        stream format's bytes after its end are reported, not refused, and
        ``one_stream`` means what it means there), except that raw ``LZMA`` and
        ``LZMA2`` need properties this call does not take. ``max_size`` is a cap, not
        the exact length :meth:`decompress`'s ``size`` is: the codecs that need one
        to decode, ``LZO`` (raw LZO1X) and ``LZ4``, which here is one raw LZ4 block
        with no frame, get it as the most the block decodes to. The caller's decoder
        limits, process isolation, accelerator settings and ``FormatPolicy`` apply,
        as for :meth:`decompress`. The decoded block is held in memory, so a
        ``max_size`` above ``DecoderLimits.max_decoder_memory`` raises
        ``ResourceLimitError`` before anything decodes.

        A block that decodes to more than ``max_size`` bytes, or whose data ends before
        its stream does, raises ``CorruptionError``: the block was handed over whole,
        so it is damaged, not cut off. A block that must decode to an exact length is
        the caller's to check. Raw ``LZMA`` and ``LZMA2``, and a ``max_size`` that is
        not an ``int`` of 0 or more, raise ``PluginError``. A context archivey did not
        build raises ``ArchiveyUsageError``.
        """
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 0:
            raise PluginError(
                f"decompress_block() takes a max_size of 0 or more, not {max_size!r}"
            )
        decode = self._decompress_block
        if decode is None:
            raise ArchiveyUsageError(
                "decompress_block() is for a reader that archivey opened"
            )
        return decode(data, method, max_size, one_stream)

    @_while_open
    def inflate(
        self,
        data: bytes,
        max_size: int,
        *,
        wbits: int = 15,
        dictionary: bytes | None = None,
    ) -> tuple[bytes, bool]:
        """The first ``max_size`` bytes that ``data`` inflates to, and whether the
        deflate stream ended there. Bytes after its end are ignored.

        For a small deflate block a reader decodes itself: a compressed header or table,
        or a block that continues the one before it (CAB's MSZIP), which
        :meth:`decompress_block` cannot decode. Call this rather than ``zlib``: under
        ``ProcessIsolation.NATIVE_DECODERS`` the caller is promised that no native
        decoder reads archive data in its own process, and zlib is one.

        ``wbits`` is as for ``zlib.decompressobj``: 15 for a zlib stream, -15 for raw
        deflate. ``dictionary`` is the output the block may refer back to, its last
        32 KiB at most.

        ``CorruptionError`` on damaged data. The result is held in memory, so
        ``max_size`` is the caller's to bound; it counts against no limit until the
        bytes are returned to a caller or given to :meth:`charge_listing_decoded`.
        One that is not an ``int`` of 1 or more raises ``PluginError``.
        """
        from archivey.internal.block_inflate import inflate_block
        from archivey.internal.config import ProcessIsolation

        isolation = self._config.process_isolation
        chain = None
        if isolation is ProcessIsolation.NATIVE_DECODERS:
            chain = self._block_chain(dictionary)
        output, ended = inflate_block(
            isolation,
            data,
            max_size,
            wbits=wbits,
            dictionary=dictionary,
            stream=chain,
        )
        if chain is not None:
            window = (dictionary or b"") + output[-_DEFLATE_WINDOW:]
            self._last_inflated = (window[-_DEFLATE_WINDOW:], chain)
        return output, ended

    def _block_chain(self, dictionary: bytes | None) -> object:
        """What stands for the stream a block belongs to, where a decoder child counts
        the streams it served: the last call's object when ``dictionary`` is the output
        that call left, and a new one otherwise.

        So the blocks of one CAB folder count as one stream, and each folder's first
        block, which has no dictionary, starts a new one. Folders read in turn count
        each block, which ends a child sooner, unless their data is the same. A bare
        object, since an idle child holds on to it."""
        last = self._last_inflated
        if dictionary and last is not None and last[0] == dictionary:
            return last[1]
        return object()


class _FormatReader(ABC):
    """One open archive: what :class:`IndexedReader` and :class:`SequentialReader`
    share."""

    def archive_info(self) -> ReaderArchiveInfo:
        """Archive-level details. The default says nothing beyond the defaults."""
        return ReaderArchiveInfo()

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        """Map an exception from the plugin's library to an archivey exception.

        Return ``None`` to let ``exc`` propagate as it is, or to fall back to
        :meth:`FormatHandler.translate_exception`. An archivey exception the plugin
        raises itself (``CorruptionError``, ``TruncatedError``,
        ``UnsupportedFeatureError``) needs no translation.
        """
        return None

    def close(self) -> None:  # an optional hook, empty by default
        """Release what ``open()`` acquired. archivey closes the source itself."""


if TYPE_CHECKING:
    # The old public name, for a plugin that still imports it (``__getattr__``).
    FormatReader = _FormatReader


class IndexedReader(_FormatReader, Generic[LocatorT]):
    """A format with an index: list the members, then open any one of them.

    Parametrize it with the locator type, ``IndexedReader[tuple[int, int]]``, so a
    type checker matches what :meth:`iter_members` yields with what
    :meth:`open_member` receives. archivey never looks inside a locator.

    Threads: archivey calls the methods of one reader from one thread at a time. A
    stream that :meth:`open_member` returned may be read while other streams of the same
    reader are open, each by one thread at a time.

    archivey serializes your reader's methods and the reads of the streams it returns
    with one lock per reader; you need no lock of your own. archivey never calls a
    stream's ``close()`` while one of its reads runs, and never tears your reader down
    while one of its methods runs. :meth:`translate_exception` is the one method called
    without that lock: map the exception you are given, and read no state of the reader
    or its library there."""

    listing_cost: ClassVar[ListingCost] = ListingCost.INDEXED
    """What :meth:`iter_members` does to find the members, for the cost receipt:
    ``INDEXED`` reads an index, ``REQUIRES_SCANNING`` walks headers through the file,
    and ``REQUIRES_DECOMPRESSION`` decompresses the archive's data (a macOS package,
    whose files are inside compressed payloads). A reader that decompresses only the
    index is ``INDEXED``. archivey takes the list as cheap to read only when this is
    ``INDEXED``."""

    @abstractmethod
    def iter_members(
        self,
    ) -> (
        Iterator[MemberRecord[LocatorT]]
        | Generator[MemberRecord[LocatorT] | NeedsPassword[Any, Any], Any, None]
    ):
        """Yield every member once, in archive order. The order must be the same on a
        second call. The last current member of a name is its current version. A reader
        whose format marks old versions or deleted files itself sets ``is_current = False``
        on them before yielding them, and archivey keeps that.
        Where the listing itself is encrypted, yield a :class:`NeedsPassword` (with no
        ``then``) and take its winner back from the
        yield: ``unlocked, verdict = yield NeedsPassword(...)``."""

    @abstractmethod
    def open_member(
        self, member: ArchiveMember, locator: LocatorT
    ) -> MemberData | NeedsPassword[Any, MemberData]:
        """Open the data of a ``FILE`` member. ``locator`` is the one its
        :class:`MemberRecord` carried. An encrypted member returns a
        :class:`NeedsPassword` whose ``then`` returns the :class:`MemberData`."""


class SequentialReader(_FormatReader):
    """A format of header, data, header, data: read in one forward pass, so from a
    pipe as well as a file.

    The reader parses headers and archivey owns the data. :meth:`walk` reads a header
    from the stream and yields a :class:`MemberSpan` saying that the next
    ``data_length`` bytes are the member's data. archivey hands those bytes to the
    caller as the member's stream and, before it resumes the walk, skips whatever the
    caller left unread. The walk then reads any padding and the next header. On a
    seekable source archivey records where each member's data starts, so
    ``open_archive(path).open(name)`` reads it directly, with no walk.

    Threads, in three rules:

    1. archivey calls the methods of one reader from one thread at a time.
    2. A pass has the reader to itself from its start to its last cleanup step:
       nothing else reads the archive while it runs. Outside a pass, each open member
       stream that reads its data through a walk has a walk of its own, so ``walk()``
       may run again while an earlier walk is open; keep a walk's state in the
       generator.
    3. A member's stream may be read while other streams of the same reader are
       open, each by one thread at a time.

    archivey serializes your reader's methods and the reads of the streams it returns
    with one lock per reader; you need no lock of your own. archivey never calls a
    stream's ``close()`` while one of its reads runs, and never tears your reader down
    while one of its methods runs. :meth:`translate_exception` is the one method called
    without that lock: map the exception you are given, and read no state of the reader
    or its library there."""

    link_target_in_data: ClassVar[bool] = False
    """``True`` when a symlink's target is its data (CPIO). archivey reads it while
    walking, up to 4096 bytes, drops NULs at its end, and decodes it as
    :meth:`ReaderContext.decode_name` does. A longer one, or one that does not match the
    span's digests, is reported and left unset."""

    data_on_demand: bool = False
    """``True`` when the walk lists every member from a header at the start of the
    archive, and each span's :attr:`MemberSpan.data` reads the rest of the archive
    only when it is read (RPM: the file list is in the header, the data in a
    compressed payload after it). archivey then closes a span's ``data`` unread when
    the walk moves on, instead of reading what is left of it, so listing decodes
    nothing past the header, and the cost receipt says the listing is indexed.

    The data streams of one walk share that walk's position in the archive, which
    only moves forward: reading one member's data may skip past the data of members
    yielded before it, and a stream whose data the walk is already past raises
    ``CorruptionError`` when read. archivey reads a pass's members in the order the
    walk yields them, and opens a member out of that order with a walk of its own,
    started over from the start of the archive, as for any ``data``.

    The data must be the walk's own bytes, read through the walk's stream or the
    layer it decompressed (:meth:`ForwardStream.decompress`), not decoded again:
    archivey counts a compressed layer's bytes against the decoded-bytes limits
    (``max_decoded_bytes``) as the layer decodes them, so it does not count the
    data streams over that layer a second time.

    A reader that learns from the archive which way it is sets it on itself, before the
    walk yields its first member."""

    @abstractmethod
    def walk(
        self, stream: ForwardStream
    ) -> (
        Iterator[MemberSpan]
        | Generator[MemberSpan | NeedsPassword[Any, Any], Any, None]
    ):
        """Yield every member once, and return at the end of the archive. Each span's
        data starts where the stream is when it is yielded, so the stream only moves
        forward; members usually come in archive order, but a format may need another
        (a hard link listed before the member it names must wait for it, since a link
        names an earlier member). Check what the format puts at its end (a trailer, an
        end marker) here, and raise ``CorruptionError`` or ``TruncatedError`` for
        damage: archivey keeps the members yielded before it. On a seekable source
        archivey may walk again from the start, with a new stream; the members and
        their order must be the same. A walk may start while an earlier one is still
        open (to reach decoded ``MemberSpan.data`` again, possibly from several
        threads), so keep a walk's state in the generator, not on the reader. Where
        what follows is encrypted, yield a :class:`NeedsPassword` (with no ``then``)
        and take its winner back from the yield:
        ``unlocked, verdict = yield NeedsPassword(...)``."""


class FormatHandler(ABC):
    """What every format declares: what identifies it, and the modules it needs.
    Subclass :class:`IndexedFormatHandler` or :class:`SequentialFormatHandler`, not
    this class: each adds the method that opens its shape of reader. Never
    instantiated by a caller; archivey makes the instance it opens with."""

    format: ClassVar[ArchiveFormat]
    """The format, with ``StreamFormat.UNCOMPRESSED``. A plugin gives it a name no
    other container or compression has: ``ArchiveFormat("ace")``. Another case, or
    ``-`` for ``_``, does not make a name free: registration refuses it. A handler that
    replaces a built-in reader through ``FormatPolicy(replace=)`` uses the built-in
    format, such as ``ArchiveFormat.ZIP``, and is not registered."""

    extensions: ClassVar[tuple[str, ...]] = ()
    """File extensions with the dot (``".ace"``). An extension a built-in format uses
    (``".cpio"``) is refused at registration. A replacement plugin declares none: the
    built-in detection finds its files."""

    magic: ClassVar[tuple[Magic, ...]] = ()
    """Exact signatures. One counts only when no built-in signature matched. A
    replacement plugin declares none."""

    probe: ClassVar[Callable[[bytes], DetectionConfidence] | None] = None
    """A content check for a format with no exact signature. It gets only the bytes
    detection already read from the start of the source, and runs after every
    built-in probe. A replacement plugin declares none.

    It answers with a verdict: :attr:`DetectionConfidence.REJECTED
    <archivey.detection.DetectionConfidence.REJECTED>` when the bytes are not the format,
    :attr:`DetectionConfidence.GUESS <archivey.detection.DetectionConfidence.GUESS>` for a
    weak match, :attr:`DetectionConfidence.PROBABLE
    <archivey.detection.DetectionConfidence.PROBABLE>` for a match. A probe that only tells
    yes from no answers ``PROBABLE`` or ``REJECTED``. archivey reports the verdict as
    the detection's confidence, and reports a ``GUESS`` as ``PROBABLE`` when the
    source's extension names the format. Inside a compressor, a ``GUESS`` the extension
    does not raise is no match: the source stays the compressed file. Any other answer,
    ``None``, a bool or ``CERTAIN`` among them, is a plugin bug: archivey logs it and
    takes it as no match, as it does a probe that raises."""

    uses_encoding: ClassVar[bool] = False
    """Whether the reader applies the caller's fallback encoding (through
    :meth:`ReaderContext.decode_name`). When ``False``, :attr:`ReaderContext.encoding`
    is ``None``, and ``decode_name()``, ``decode_name_and_encoding()`` and
    ``open_nested()`` ignore ``ArchiveyConfig.fallback_encoding``. A
    member's fallback codec is reported from its
    :attr:`~archivey.ArchiveMember.name_encoding`
    (:meth:`ReaderContext.decode_name_and_encoding`)."""

    # Private: a built-in reader that reports MEMBER_NAME_FALLBACK_ENCODING itself, so
    # the listing adds no report of its own.
    _reports_own_name_fallback: ClassVar[bool] = False

    supports_password: ClassVar[bool] = False
    """Whether the format can be encrypted, so that its reader may hand archivey a
    :class:`NeedsPassword` request. When ``False``, a ``password=`` value (or a list of
    them) given for it is reported as unused, and a request is a plugin bug."""

    requires: ClassVar[tuple[str, ...]] = ()
    """Modules the reader imports. The format reports ``FormatSupport.NONE`` when one
    is missing."""

    install_hint: ClassVar[str | None] = None
    """What to install when a module in ``requires`` is missing."""

    extra_keys: ClassVar[tuple[ExtraKey[Any], ...]] = ()
    """The format's own keys in ``ArchiveMember.extra`` and ``ArchiveInfo.extra``, as
    :class:`~archivey.types.ExtraKey` constants. A caller reads a value through the
    constant and gets its type. The keys archivey shares between formats (the
    ``EXTRA_*`` constants of :mod:`archivey.types`) are not listed, nor are the keys of
    members handed on from :meth:`ReaderContext.open_nested`, which are the inner
    format's. archivey does not check what the reader sets at run time."""

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        """Map an exception from the plugin's library to an archivey exception.

        Asked about an exception raised in :meth:`open`, before there is a reader, and
        about any exception the reader's own ``translate_exception`` returns ``None``
        for. A plugin whose translation needs no state from the open archive defines
        it here only. Return ``None`` to let ``exc`` propagate as it is.
        """
        return None


class IndexedFormatHandler(FormatHandler):
    """A format with an index, read from a seekable source: :meth:`open` returns an
    :class:`IndexedReader`. A pipe is refused before :meth:`open` is called."""

    non_seekable_reason: ClassVar[str | None] = None
    """Why the format needs a seekable source: the clause the ``StreamNotSeekableError``
    a pipe gets gives (``"its index is at the end of the file"``). ``None`` gives a
    generic reason."""

    @abstractmethod
    def open(
        self, source: ReaderSource, context: ReaderContext
    ) -> IndexedReader[Any] | NeedsPassword[Any, IndexedReader[Any]]:
        """Open the archive. Raise ``CorruptionError`` or ``TruncatedError`` when its
        structure is damaged, as a built-in reader does. An archive encrypted as a
        whole returns a :class:`NeedsPassword` whose ``then`` returns the reader."""


class SequentialFormatHandler(FormatHandler):
    """A format read in one forward pass: :meth:`open_sequential` returns a
    :class:`SequentialReader`. There is no seekable source to hand over, since the
    archive may be a pipe. Its bytes reach :meth:`SequentialReader.walk`.

    Registering one also registers the format inside each single-file compression
    stream archivey decodes, as ``ArchiveFormat(<container>, StreamFormat.GZIP)`` and
    so on, with each extension followed by the compressor's (``.cpio.gz``). The walk
    reads the decoded bytes. Detection finds the format inside a compressor by its
    :attr:`~FormatHandler.magic` in the first 512 decoded bytes, so each magic must end
    within them. A format with no reliable magic is found there by its
    :attr:`~FormatHandler.probe` on those same 512 bytes, where the extension names it
    inside the compressor (``.ace.gz``) or ``always_probe_content`` is set, as on an
    uncompressed source."""

    @abstractmethod
    def open_sequential(self, context: ReaderContext) -> SequentialReader:
        """Make the reader. Nothing is read yet: a format whose start does not parse
        raises from the first step of :meth:`SequentialReader.walk`, which archivey
        takes when it opens the archive."""


def register_format(
    handler: type[IndexedFormatHandler | SequentialFormatHandler],
    *,
    provider: str | None = None,
) -> None:
    """Make archivey read the format ``handler`` declares, in this process.

    Register before other threads open archives: detection reads the registry
    without the registration lock.

    After the call, ``open_archive``, ``detect_format``, ``format_availability``, the
    format lists and ``format="<extension>"`` all know the format. There is no way to
    remove a registration.

    ``provider`` is the name of the distribution that ships the handler, for
    :attr:`FormatInfo.provider <archivey.detection.FormatInfo.provider>` and
    ``FormatPolicy(providers=)``. Without one, the format runs only in a call whose
    policy does not restrict providers: no value of ``providers=`` allows it.
    ``"archivey"``, the name of an installed package that adds formats of its own, and
    anything that is not a distribution name are refused.

    Raises ``ArchiveyUsageError`` when ``handler`` subclasses neither
    :class:`IndexedFormatHandler` nor :class:`SequentialFormatHandler`, when the format
    is registered already, when its container value is a built-in's or another
    plugin's, or when one of its extensions or signatures is another format's.
    """
    # Imported here: the registry imports the backends, and they import this module's
    # neighbours, so a module-level import would be circular for a caller that imports
    # archivey.formats first.
    from archivey.internal.plugin_registration import register_plugin
    from archivey.internal.registry import registration_lock

    with registration_lock():
        register_plugin(handler, provider=provider)


class ProviderStatus(Enum):
    """What archivey made of an installed package that has an ``archivey.plugins`` entry
    point."""

    LOADED = "loaded"
    """At least one of its formats or methods is registered. None of its code need have run."""
    NOT_LOADED = "not loaded"
    """This process does not load installed packages by itself, and has not named this
    one (:func:`load_provider`)."""
    REFUSED = "refused"
    """Its metadata does not say which files are its own, another package has the same
    top-level name, or each of its formats takes a name or a signature of another."""
    UNREADABLE = "unreadable"
    """Its ``archivey-manifest.toml`` is missing or wrong."""
    INCOMPATIBLE = "incompatible"
    """It needs a version of this interface that this archivey does not have
    (:data:`API_VERSION`)."""


@dataclass(frozen=True)
class ProviderInfo:
    """One installed package that adds formats, as :func:`list_providers` lists it."""

    name: str
    """The distribution's name as ``FormatPolicy(providers=)`` takes it:
    ``archivey_dmg`` is ``"archivey-dmg"``."""

    version: str
    status: ProviderStatus

    formats: tuple[ArchiveFormat, ...] = ()
    """The formats it reads by default. A compressed file type is listed as the file of
    its own, ``ArchiveFormat(ContainerFormat.RAW_STREAM, <stream>)``."""

    problems: tuple[str, ...] = ()
    """Why it is not loaded, or for a loaded one what was left out: an extension another
    format has, a format that another package or archivey reads by default, with what to
    pass to ``FormatPolicy(replace=)`` to read with this one."""

    methods: tuple[CompressionAlgorithm, ...] = ()
    """The compression methods it decodes that only containers use, such as ZIP's
    Shrink."""


def list_providers() -> list[ProviderInfo]:
    """The installed packages with an ``archivey.plugins`` entry point, by name, and what
    archivey made of each. Runs none of their code.

    archivey itself is not listed, nor a ``provider=`` that a program gave to
    :func:`register_format`. The call checks that no other installed package has a
    loaded package's top-level name, which reads the file list of everything
    installed: tens of milliseconds in a large environment.
    """
    from archivey.internal import autoload
    from archivey.internal.registry import get_registry

    get_registry()
    return list(autoload.installed())


def disable_autoload() -> None:
    """Do not load installed packages in this process: archivey then reads its own
    formats, those a program registers, and those of a package named to
    :func:`load_provider`.

    Call it before the first archive is opened or format looked up. After that it raises
    ``ArchiveyUsageError``, since the packages are loaded. The environment variable
    ``ARCHIVEY_PLUGIN_AUTOLOAD=0`` does the same from outside the program. To bar a
    package in one call only, use ``FormatPolicy(providers=)``.
    """
    from archivey.internal import autoload
    from archivey.internal.registry import registration_lock

    with registration_lock():
        autoload.disable()


def load_provider(name: str) -> None:
    """Load the formats of the installed package ``name``, for a process that does not
    load them all (:func:`disable_autoload`). Does nothing for one already loaded.

    Call it before other threads open archives, as :func:`register_format`. Like the
    automatic loading, it reads the package's manifest and runs none of its code. Of two
    packages with one format, the one loaded first reads it by default, so load a
    package whose manifest says ``experimental`` last.

    Raises ``PackageNotInstalledError`` when no such package is installed or archivey
    cannot use it, and ``ArchiveyUsageError`` when ``name`` is not a distribution name.
    """
    from archivey.internal import autoload
    from archivey.internal.registry import get_registry, registration_lock

    registry = get_registry()
    with registration_lock():
        autoload.load_one(registry, name)


class Decompressor(Protocol):
    """One stream's decoder, as :meth:`CodecHandler.decompressor` returns it.

    The interface of the standard library's ``bz2.BZ2Decompressor`` and
    ``lzma.LZMADecompressor``, which ``lz4.frame.LZ4FrameDecompressor`` and Python
    3.14's ``compression.zstd.ZstdDecompressor`` share, so a decoder from such a
    library is returned as it is.

    A decompressor for a format with no end mark may also have an ``end_input()`` method.
    archivey calls it once, when the input has ended and :attr:`needs_input` is true.
    It returns nothing, and raises when the stream cannot end at that point. Output
    the decompressor held back until it knew the input ended is then read with
    ``decompress(b"", max_length)``, called again until :attr:`eof` is set. When a
    call returns nothing, or :attr:`needs_input` turns true, before :attr:`eof` is
    set, or there is no ``end_input()``, the stream is truncated.

    An ``EOFError`` raised from :meth:`decompress` or ``end_input()`` means the input
    ended inside the stream: unless :meth:`CodecHandler.translate_exception` maps it,
    archivey reports it as ``TruncatedError``.
    """

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        """Decode ``data`` and return at most ``max_length`` bytes (all of them when
        it is negative). Input that the limit leaves undecoded is kept for the next
        call, which archivey makes with ``b""`` while :attr:`needs_input` is false.
        Raise on data that is not this format."""
        ...

    @property
    def eof(self) -> bool:
        """Whether the end of the stream was reached and every byte of its output
        returned. While a ``max_length`` holds output back, it stays false."""
        ...

    @property
    def unused_data(self) -> bytes:
        """The bytes fed after the end of the stream, once :attr:`eof` is true."""
        ...

    @property
    def needs_input(self) -> bool:
        """False while more output can come without more input."""
        ...


class RestartableDecompressor(Decompressor, Protocol):
    """A :class:`Decompressor` that a new decode can start inside its stream, at the
    start of a block, as a seek does: what a handler with
    :attr:`CodecHandler.restart_points` returns.

    archivey asks it for the blocks it began after each call that decodes, and keeps
    them as places a seek can start from when the caller wants seeking. A seek then
    builds a new decompressor at the block (:attr:`CodecCall.restart`) and feeds it the
    input from the block's first byte, so it decodes from that block rather than from
    the start of the stream. The rules:

    - A decompressor built at a block gives the same bytes from there as a decode from
      the start, and raises at the same output offset on damaged data.
    - Every decode reports an equal :class:`BlockStart` for a block: the same offsets
      once counted from the start of the data, and an equal ``state``. Of two blocks at
      one output offset (a block with no output, then the next), archivey keeps the
      later. A decode that reports, at an output offset where archivey still keeps a
      block, one with another input offset or state raises ``CorruptionError``.
    """

    def block_starts(self) -> list[BlockStart]:
        r"""The blocks not reported yet, in input order, each with its offsets from this
        decompressor's first input and output byte: those begun since the last call, and
        any held back from an earlier call until its ``state`` was known (a block whose
        state depends on data after it). A block with no output may be reported or left
        out, and a block may be reported before its output comes, past the output a call
        capped by ``max_length`` returned, or after its output, in a later call. Both
        offsets are non-negative ``int`` values, ``input_offset`` no larger than the
        input fed so far, and ``state`` a small plain value (:class:`BlockStart`);
        archivey raises ``PluginError`` for any other, whether or not it keeps
        the block. A block may be reported before its output; archivey holds at most 64
        such blocks at once, and a block reported while 64 are held is not kept on
        that pass. A block whose ``output_offset`` is past the output its stream ends
        with raises ``PluginError`` when the stream ends."""
        ...


@functools.cache
def _native_codec() -> Any:
    """``archivey.internal.native_codec``, imported at its first use (it imports
    this module) and once: an import statement in :meth:`CodecCall.native` would
    cost more than the rest of the call on Python 3.11, for every frame of a
    stream. The module, not its function, so a test's patch of it still applies."""
    from archivey.internal import native_codec

    return native_codec


@dataclass(frozen=True)
class CodecCall:
    """What archivey knows about the data one :meth:`CodecHandler.decompressor` call
    decodes, beyond its bytes. Built by archivey; a handler only reads it."""

    size: int | None = None
    """The decoded size a format reader passed to :meth:`ReaderContext.decompress`:
    the most the data may decode to. ``None`` for a file of the format, and when the
    reader passed none."""

    properties: bytes | None = None
    """The coder properties a format reader passed to
    :meth:`ReaderContext.decompress`, as the container stores them, for the codec to
    parse. ``None`` for a file of the format, and when the reader passed none."""

    limits: DecoderLimits = field(default_factory=DecoderLimits)
    """The caller's decoder limits. A decoder whose data declares a working set (a
    window, a dictionary, a block size) refuses one over
    :attr:`DecoderLimits.max_decoder_memory` with ``ResourceLimitError`` before it
    allocates it. archivey applies the ratio limits to the output itself."""

    probe_bound: int | None = None
    """Set while detection decodes the start of the data to look inside it: the most
    output it reads. A decoder that would reserve much more than this for a size the
    data declares may raise ``ResourceLimitError`` instead, which detection reads as
    "can't tell". ``None`` for every other read."""

    restart: BlockStart | None = None
    """For a handler with :attr:`CodecHandler.restart_points`: the block a seek starts
    this decompressor at, inside a stream, with its offsets in the whole data and the
    state it was reported with. The input then starts at the block's first byte.
    ``None`` at the start of a stream."""

    method_id: int | None = None
    """For a ZIP member: its compression method's number. One codec may serve several:
    Reduce is methods 2 to 5, and the number says which compression factor. ``None``
    everywhere else: a file of the format, a member of another container, and data a
    format reader passed to :meth:`ReaderContext.decompress`."""

    method_flags: int = 0
    """For a ZIP member: its general-purpose flags, whose bits 1 and 2 hold settings of
    some methods (Implode's window and trees). ``0`` where :attr:`method_id` is
    ``None``."""

    # What ``speedup()`` needs, set by archivey (``codec_adapter``): the caller's
    # excluded libraries and isolation, and the lease of what it hands out. Internal.
    # An init-only argument, kept on the instance by ``__post_init__``: not a field,
    # so ``fields()`` and ``asdict()`` show the documented ones, while
    # ``dataclasses.replace`` still passes it on (it reads an init-only argument with
    # a default from the instance). A copied call asks with the caller's policy, and
    # what it hands out is given back with the stream.
    _speedups: InitVar[object] = None
    # What ``reopen_input()`` reads, set by archivey for each decompressor it builds
    # (``framed_decoder``): a callable that returns a new reader, or ``None``. Kept the
    # same way as ``_speedups``.
    _reopen_input: InitVar[object] = None

    def __post_init__(self, _speedups: object, _reopen_input: object) -> None:
        object.__setattr__(self, "_speedups", _speedups)
        object.__setattr__(self, "_reopen_input", _reopen_input)

    @override
    def __getstate__(self) -> dict[str, object]:
        # A pickled or deep-copied call reads no input again: the reader is a
        # closure over this process's source.
        state = dict(self.__dict__)
        state.pop("_reopen_input", None)
        return state

    def __copy__(self) -> CodecCall:
        # A shallow copy stays in this process, so it keeps the reader.
        copied = object.__new__(type(self))
        copied.__dict__.update(self.__dict__)
        return copied

    @overload
    def speedup(self, name: Literal["crc16_arc"]) -> Crc16 | None: ...
    @overload
    def speedup(self, name: Literal["crc32c"]) -> Crc32c | None: ...
    @overload
    def speedup(
        self, name: Literal["adc", "lzfse", "lzo1x", "lzvn", "snappy"]
    ) -> BlockDecompress | None: ...
    @overload
    def speedup(self, name: Literal["brotli"]) -> BrotliFactory | None: ...
    @overload
    def speedup(self, name: Literal["lzh"]) -> LzhFactory | None: ...
    @overload
    def speedup(self, name: Literal["lzw"]) -> LzwFactory | None: ...
    @overload
    def speedup(self, name: Literal["lzx"]) -> LzxFactory | None: ...
    @overload
    def speedup(self, name: Literal["zip_legacy"]) -> ZipLegacyFactory | None: ...
    @overload
    def speedup(self, name: SpeedupName) -> object | None: ...
    def speedup(self, name: SpeedupName) -> object | None:
        """archivey-speedups' fast decoder ``name``, or ``None`` when it can't run for
        this call, as :meth:`ReaderContext.speedup` gives it::

            make = call.speedup("lzw") or my_lzw.Decompressor

        archivey gives back the decoder child of every object made from the
        result when the stream closes, or when ``decompressor()`` raises. The
        decompressor it returns may compare equal to another, or have no hash: each
        one gives back only its own. A decoder it gives is listed in the reader's
        ``backends_used``."""
        from archivey.internal import kernels

        state = kernels.speedups_of(self)
        found = kernels.for_plugin(
            name,
            state.excluded,
            isolated=state.isolated,
            lease=state.lease,
            codec=True,
        )
        if found is not None and state.usage is not None and self.probe_bound is None:
            state.usage.note_backend("library", "archivey_speedups", state.label)
        return found

    def native(self, *args: Any, optional: bool = False, **kwargs: Any) -> Any:
        """The handler's :attr:`CodecHandler.native` object, built with ``args`` and
        ``kwargs``.

        With ``optional=True``, for a native object that only speeds up a Python
        decoder the handler has: ``None`` when none of the handler's
        :attr:`CodecHandler.speedups` is installed and allowed by the caller's library
        policy, or when the object must run in a decoder child and none can start, so
        the handler decodes in Python. Otherwise the object is built with
        ``libraries=``, the tuple of those it may use, in the handler's order, and
        imports only those. archivey finds them without importing them, so the
        object imports each inside ``try``/``except ImportError`` and skips one that
        fails. If the object has a ``libraries_used()`` method, it
        returns those it uses: archivey lists them in ``ArchiveReader.backends_used``,
        and returns ``None`` when it uses none (one that imports but cannot decode).
        archivey asks once, right after building the object; where the object runs in
        a decoder child, the handler's later calls get that answer without asking the
        child again. So the answer must not change once the object is built.
        Without that method, every library passed is listed. If it has a
        ``libraries_failed()`` method, it returns a dict of each library passed that
        was found but failed to import, to why (a string): archivey logs a warning for
        each once per process and place (in a decoder child, or in the caller's
        process), always in the caller's process (a decoder child's own log is not
        kept), and passes it to no later object that runs in the place where it failed.
        A library that failed in a decoder child is still passed to objects in the
        caller's process, and the other way round.

        Without ``optional``, it is the object itself, or, where the caller's
        ``ArchiveyConfig.process_isolation`` and :attr:`CodecHandler.native_isolation`
        put it in a decoder child, a stand-in with the same methods and the ``eof``,
        ``needs_input``, ``unused_data`` and ``unconsumed_tail`` attributes. The
        arguments must be values ``marshal`` can send (bytes, numbers, strings and
        containers of them).

        An exception the object raises of a type in
        :attr:`CodecHandler.native_errors` becomes a :class:`NativeError`, in both
        places. An unlisted one propagates as a bug. A child's stand-in rebuilds it
        as itself when it is one of ``ValueError``, ``EOFError``, ``MemoryError``,
        ``OverflowError``, ``OSError``, ``RuntimeError``, ``TypeError``,
        ``SystemError``, ``IndexError``, ``KeyError`` or ``NotImplementedError``, and
        any other type as an error of its own, so only a listed type gives the same
        result in both places. A Rust panic in the
        constructor or a method raises ``CorruptionError``, and the object is not used
        again. Attribute reads (``eof`` and the like) are not guarded: keep them plain
        field reads.

        archivey gives back the decoder child when the stream closes, when
        ``decompressor()`` raises, or when the codec drops the object, whichever
        comes first. It also calls the object's own ``close`` then, once, if it has
        one, did not panic and its child can still take a request; that ``close`` is
        never re-run in a fresh child, and an error from it is logged and dropped.
        The stand-in's own ``close`` is that same call, so an error from the
        object's ``close`` never reaches the codec: check the end of a stream
        through ``eof`` or a method. Raises ``ResourceUnavailableError`` when the
        object must run in a child and none can start, and ``PluginError``
        when the handler declares no :attr:`CodecHandler.native`."""
        return _native_codec().build_native(self, args, kwargs, optional=optional)

    def check_decoder_memory(
        self, declared: int, *, what: str, counted_from: str | None = None
    ) -> None:
        """Refuse a decoder allocation the data declares above :attr:`limits`'
        ``max_decoder_memory``, with ``ResourceLimitError``, as
        :meth:`ReaderContext.check_decoder_memory` does for a format reader: call it
        before the decoder allocates. The declaration is noted in the reader's
        resource usage, as the reader's own are."""
        from archivey.internal import kernels
        from archivey.internal.config import check_decoder_memory

        _check_declared(declared, codec=True)
        check_decoder_memory(
            declared,
            limits=self.limits,
            what=what,
            counted_from=counted_from,
            usage=kernels.speedups_of(self).usage,
        )

    def reopen_input(self) -> BinaryIO | None:
        """The decompressor's input opened again, for a decoder that must decode part
        of it a second time: the ``brotli`` package fails the same way on damaged data
        and on bytes after the end of a stream, and Brotli's handler tells the two apart
        by decoding again up to the failure.

        - Each call gives a new, independent reader, which can seek.
        - Its offset 0 is the first byte fed to this decompressor, also for one built
          at a restart point (:attr:`restart`): not the start of the file.
        - It reads to the end of the data, past the end of the stream too.
        - It is valid only during the active decode: read it inside a call archivey
          makes to the decompressor, and not after the stream closes. Reading it does
          not move the decode.

        ``None`` when the data cannot be read twice (a pipe), and for a call made
        outside a decode."""
        again = cast(
            "Callable[[], BinaryIO | None] | None", self.__dict__.get("_reopen_input")
        )
        return None if again is None else again()

    def core_decompressor(self, stream_format: StreamFormat) -> Decompressor:
        """A decoder of archivey's own for one ``stream_format`` stream inside this
        call's data, for a format that wraps a core one: Apple's pbzx keeps each chunk
        as an xz stream. Only ``StreamFormat.XZ`` is served for now.

        The decoder decodes one xz stream; bytes fed after its end are in its
        ``unused_data``. It runs under this call's :attr:`limits`, refusing a
        dictionary over ``max_decoder_memory`` before it allocates it, and under the
        caller's process isolation, and the dictionary each stream declares is
        counted in the caller's resource usage, as for a ``.xz`` file. It refuses a
        block that runs a filter the caller's ``FormatPolicy`` excludes, and reports a
        check liblzma cannot compute as ``DIGEST_UNVERIFIABLE``. It raises
        archivey's own exceptions (``CorruptionError``, ``ResourceLimitError``,
        ``UnsupportedFeatureError``), so :meth:`CodecHandler.translate_exception`
        need not know the library behind it. It gives back its decoder child when
        its xz stream ends, and archivey gives back one it still holds when the
        stream closes, or when ``decompressor()`` raises, as for :meth:`speedup`.

        Raises ``PluginError`` for any other ``stream_format``."""
        from archivey.internal.codec_adapter import core_decompressor

        return core_decompressor(self, stream_format)


class NativeError(Exception):
    """An exception a codec's native decoder raised, of a type the codec lists in
    :attr:`CodecHandler.native_errors`, as :meth:`CodecHandler.translate_exception`
    receives it: the same whether the object ran in this process or in a decoder
    child. ``type_name`` is the original type's name and ``message`` its ``str()``;
    in this process the original is the ``__cause__``. Not an ``ArchiveyError``: one
    that ``translate_exception`` does not map propagates as a bug."""

    def __init__(self, type_name: str, message: str) -> None:
        super().__init__(type_name, message)
        self.type_name = type_name
        self.message = message

    @override
    def __str__(self) -> str:
        return f"{self.type_name}: {self.message}"


class ProbeContext(Protocol):
    """What detection gives a :attr:`CodecHandler.probe` that takes a keyword-only
    ``context`` parameter: for a format with no signature at all, whose probe must
    read past the bytes it is handed, or decode them, to tell (Brotli). archivey
    makes one for each probe call; a probe never makes one.

    Everything it reads and decodes is held to the detection budget and the
    caller's decoder limits, as core's own probes are, and runs under the caller's
    ``ArchiveyConfig.process_isolation``: a probe given one cannot make detection
    read or decode more of an untrusted source than core's probes may.
    """

    @property
    def source_length(self) -> int | None:
        """The source's length in bytes, when detection knows it cheaply; ``None``
        when it does not. Do not reject on an unknown length."""
        ...

    def read_at(self, offset: int, length: int) -> bytes | None:
        """``length`` bytes of the source at ``offset``, fewer at its end. ``None``
        when the detection budget does not reach them: the probe then keeps the
        answer it has, and must not reject for it. On a pipe it waits for the
        bytes, so prefer :meth:`read_available` there."""
        ...

    def read_available(self, offset: int, length: int) -> tuple[bytes, bool] | None:
        """It waits for the first byte at ``offset``, then returns the bytes there
        that have arrived, up to ``length``, and whether the source has ended: for a
        source that is still arriving (a pipe). Fewer than ``length`` bytes do not
        mean the source ended: a pipe whose writer holds it open after a whole stream
        is still recognized. On any other source, :meth:`read_at` with the end told
        by a short read. ``None`` as for :meth:`read_at`."""
        ...

    @overload
    def decodes(self) -> bool: ...
    @overload
    def decodes(self, end: int) -> bool | None: ...
    def decodes(self, end: int | None = None) -> bool | None:
        """Whether the codec's own decompressor decodes the start of the source
        without an error, under the caller's limits and isolation.

        With no ``end``: the bytes the probe was handed, and always an answer. When
        they are the whole source, a stream that has not ended by its last byte does
        not decode. With ``end``: the source's first ``end`` bytes, which the stream
        may run past, read under the detection budget; ``None`` when the budget or
        the source does not reach that far (an ``end`` past ``source_length``
        included), so the probe keeps the answer it has.

        A decoder over the caller's ``max_decoder_memory`` raises
        ``ResourceLimitError``: let it propagate, and detection records that it
        could not tell."""
        ...


class _ProbeWithContext(Protocol):
    """A :attr:`CodecHandler.probe` that opts into a :class:`ProbeContext`."""

    def __call__(
        self, prefix: bytes, /, *, context: ProbeContext
    ) -> DetectionConfidence: ...


class CodecHandler(ABC):
    """One compression stream format: what identifies it, and its decoder. Never
    instantiated by a caller; archivey makes one instance at registration.

    archivey reads the decoder's output the way it reads its own codecs': under the
    caller's ratio and size limits, with a backward seek decoding again from the start,
    and with the same rules for the end of the data. Input that ends inside a stream
    raises ``TruncatedError``. After a stream's end, zeros are padding. With
    :attr:`concatenated`, bytes that start with the :attr:`magic` at offset 0 begin
    another stream, whose output follows. Any other byte there ends the data, and a
    file of the format reports it as ``ARCHIVE_TRAILING_DATA``.
    """

    stream_format: ClassVar[StreamFormat]
    """The format's name, which no other container or compression has, in any case:
    ``StreamFormat("lzham")``. It is also the file extension, without the dot."""

    extension_aliases: ClassVar[tuple[str, ...]] = ()
    """Other file extensions, with the dot, besides ``"." + stream_format.value``.
    An extension a built-in format uses is refused at registration."""

    magic: ClassVar[tuple[Magic, ...]] = ()
    """Exact signatures. One counts only when no built-in signature matched."""

    extra_keys: ClassVar[tuple[ExtraKey[Any], ...]] = ()
    """The keys :meth:`stored_metadata` sets in the member's ``extra``, as
    :attr:`FormatHandler.extra_keys` lists a format's."""

    probe: ClassVar[
        Callable[[bytes], DetectionConfidence] | _ProbeWithContext | None
    ] = None
    """A content check for a format with no exact signature. It gets the bytes
    detection already read from the start of the source, and runs after every
    built-in probe. It answers with a verdict, as :attr:`FormatHandler.probe`
    does. A probe opts into a :class:`ProbeContext`, to read further or to try its
    decoder, by a keyword-only parameter named ``context``
    (``def probe(prefix, *, context)``). A probe that cannot take ``context`` by
    keyword is called with the bytes alone, whatever else it accepts."""

    concatenated: ClassVar[bool] = True
    """Whether a stream may follow the first, its output after the first's, as
    ``cat a.gz b.gz`` makes for gzip. archivey tells a further stream by the magic at
    offset 0, so a codec with no such magic reads one stream only."""

    further_stream_magic: ClassVar[tuple[bytes, ...] | None] = None
    """For a :attr:`concatenated` codec whose further streams start with more kinds of
    magic than the file does (LZ4: a legacy stream, or one of the 16 skippable-frame
    magics ``50 2a 4d 18`` to ``5f 2a 4d 18``): every magic that starts a further
    stream. A further stream whose magic is one byte off any of them raises
    ``CorruptionError``, as for the built-in codecs. ``None``: the offset-0 magics
    of :attr:`magic`. Registration refuses it without :attr:`concatenated`, and
    refuses a magic that starts a further stream with a zero byte: zeros after a
    stream are padding."""

    checks_content: ClassVar[bool] = False
    """Whether the decoder checks every byte it decodes against a checksum the format
    requires, and raises on a mismatch before :attr:`Decompressor.eof` is true. A
    stream's verification level reads it."""

    frame_check: ClassVar[FrameCheck | None] = None
    """For a format whose check is optional per frame (LZ4): how to tell from a
    frame's first bytes whether it carries one. A single file of the format is then
    listed as checkable, and a read reports a frame without a check as it does for
    xz and zstd. Leave :attr:`checks_content` ``False``: it says every byte is
    checked. ``None``: no per-frame check."""

    requires: ClassVar[tuple[str, ...]] = ()
    """Modules the decoder imports. The codec's formats report
    ``FormatSupport.NONE`` while one is missing."""

    install_hint: ClassVar[str | None] = None
    """What to install when a module in ``requires`` is missing."""

    restart_points: ClassVar[bool] = False
    """Whether the stream is a run of blocks a decode can start at (bzip2, lzop):
    :meth:`decompressor` then returns a :class:`RestartableDecompressor`, built at
    :attr:`CodecCall.restart` when that is set, and a seek backward decodes from the
    nearest block archivey kept at or before the target, rather than from the start.
    The first block, and any block archivey did not keep, decode from the stream's
    start or from an earlier block. A decompressor that does not
    match this setting raises ``PluginError``, except while detection probes
    the data (:attr:`CodecCall.probe_bound`), when it may be a plain one."""

    native: ClassVar[str | None] = None
    """The native decoder object the codec decodes with, as ``"module:Name"``
    (``"bz3.backends:BZ3Decompressor"``), which :meth:`CodecCall.native` builds. The
    module also goes in :attr:`requires`. For a library not shaped like one decoder
    object (a one-shot function, two libraries), name a small class, or a function
    that returns the object, in a module of your package that imports only those
    libraries. ``None``: the codec is pure Python and never runs in a child
    process."""

    native_isolation: ClassVar[Literal["known_crashes", "native_decoders"]] = (
        "native_decoders"
    )
    """The lowest ``ArchiveyConfig.process_isolation`` at which :attr:`native` runs
    in a decoder child: ``"native_decoders"`` (only under
    ``ProcessIsolation.NATIVE_DECODERS``) or ``"known_crashes"`` (under the default
    ``KNOWN_CRASHES`` too, for a library with a history of memory-safety bugs).
    ``ProcessIsolation.NONE`` runs it in this process whatever this says."""

    native_errors: ClassVar[tuple[str, ...]] = ()
    """The names of the exception types :attr:`native` raises on bad data
    (``"LZ4BlockError"``, ``"error"``), matched by name alone because the module that
    raises one can differ by build. The name is the class's own ``__name__``: a class
    nested in another (``Decoder.Error``) is listed as ``"Error"``. Each reaches
    :meth:`translate_exception` as a :class:`NativeError`, whether the object ran in
    this process or in a child. A builtin type may be listed (``"OSError"``). A
    ``UnicodeDecodeError`` over bytes (a library message that is not UTF-8) arrives as
    ``RuntimeError`` with the message decoded, in both places, so list
    ``"RuntimeError"`` for it."""

    speedups: ClassVar[tuple[str, ...]] = ()
    """Modules that only speed the codec up, by import name, preferred first
    (``("google_crc32c", "crc32c")``): without them the handler decodes in Python.
    A missing one keeps the format readable and is listed in
    ``FormatAvailability.faster_with``. Each goes through the library policy as
    :attr:`requires` does. A :attr:`native` object built with
    ``call.native(optional=True)`` gets those it may use. Do not list a module of
    :attr:`requires` here."""

    checks_before_output: ClassVar[bool] = False
    """Whether every byte the decompressor returns has already passed a checksum: it
    decodes a block, checks it, and only then returns its bytes (bzip3). A member whose
    bytes all come from such blocks is verified even when the stream is damaged
    elsewhere, and a salvage search trusts the offsets of the bytes before the damage.
    :attr:`checks_content`, which has to be ``True`` too, promises less: that the check
    comes before the end."""

    holds_back_errors: ClassVar[bool] = False
    """Whether the decompressor, on bad data, first returns every good byte before
    the damage and raises only on a later call. Otherwise, on a source that can seek,
    archivey decodes that part again to find those bytes before it raises, unless
    ``ArchiveyConfig.recover_partial_data`` is ``OFF`` for a stream. A detection
    probe's decompressor need not hold back its errors."""

    metadata_head: ClassVar[int] = 0
    """How many of the file's first bytes :meth:`stored_metadata` and
    :meth:`member_name` read: at least the longest header they parse. ``0``: the format
    stores no metadata, so ``stored_metadata`` is not called and ``member_name`` gets
    no bytes."""

    def member_name(self, source_name: str | None, head: bytes) -> str | None:
        """The name of the file inside, for a format whose compressed files are not
        named by adding an extension: ``SETUP.EX_`` holds ``SETUP.EXE``. archivey calls
        it when it lists a single file of the format.

        ``source_name`` is the compressed file's name without its directory, or ``None``
        when it has none (a pipe). ``head`` is the file's first :attr:`metadata_head`
        bytes, as :meth:`stored_metadata` gets them. Return ``None`` for archivey's own
        rule: the name without the format's extension, else with ``.uncompressed`` after
        it.

        The name must be a file name alone, and one that an extraction writes under
        every policy. One with a separator, a control character or one of ``:<>"|?*`` in
        it, of nothing but dots and spaces, over 255 bytes, or that Windows reserves
        (``CON``) is not used, and archivey's own rule names the member: a crafted
        header is no error. An exception is treated as :meth:`stored_metadata`'s is. A
        result that is neither a ``str`` nor ``None`` raises ``PluginError``."""
        del source_name, head
        return None

    def stored_metadata(self, head: bytes) -> StoredMetadata | None:
        """What the file stores about the file it compressed, from ``head``: its first
        :attr:`metadata_head` bytes, or all of them for a shorter file. archivey calls
        it when it lists a single file of the format. Return ``None`` when there is
        nothing to add. A damaged header adds nothing and is left to the read, which
        raises for it: raise an ``ArchiveyError``, or an error
        :meth:`translate_exception` maps. Any other error propagates, as a bug in the
        hook. Each field of the record is checked when it is made, so a value a member
        cannot hold fails here, in the handler, with ``ValueError``."""
        del head
        return None

    def further_stream_restarts(self, head: bytes) -> bool:
        """For a :attr:`restart_points` codec whose data may hold several streams
        (:attr:`concatenated`): whether a decode can start at the stream that begins
        with ``head``, its first bytes (at least its magic). archivey then keeps that
        stream's start as a seek point, and a seek there builds a fresh decompressor
        (:attr:`CodecCall.restart` ``None``). Answer ``False`` for a stream that holds
        no output (an LZ4 skippable frame), and for one whose first block the
        decompressor reports itself. Default: ``False``."""
        del head
        return False

    def seek_index(self, source: BinaryIO) -> Generator[BlockStart, None, int | None]:
        """For a :attr:`restart_points` codec whose headers say where its blocks are
        (bzip3's block headers): a generator that reads ``source``, the compressed
        data, without decoding it, and yields a :class:`BlockStart` for each block as
        it reads its header, then returns the data's decoded size when the headers
        prove it (the last block ends exactly at the end of the data), else ``None``.

        archivey calls it at most once for a stream, when the caller declared seek
        demand (``seekable=True``) and a seek needs the blocks, and seeks from them
        before any decode has reached them. It takes the blocks one at a time and keeps
        a spaced subset when there are very many, so yield each block rather than build
        a list: then a file of millions of tiny blocks costs no more memory than one of
        a few.

        Each block holds its offsets in the whole data and the state a decompressor
        built at it needs, as :attr:`CodecCall.restart` will pass it back. Yield
        them in order: each ``input_offset`` past the one before, each
        ``output_offset`` at or past it. Of blocks at one ``output_offset`` (an
        empty block), archivey keeps the last. A decode that reports another input
        offset or state for a block of the index raises ``CorruptionError``, as for
        a block a decode reported before.

        ``source`` is at offset 0 of the compressed data, wherever a decode has
        reached, and archivey puts it back afterwards, also when the walk raises. It can
        seek; read only headers from it, and stop at the first header
        that looks wrong: the blocks before it stand, and the decode raises when it
        gets there. An ``ArchiveyError`` or an error :meth:`translate_exception` maps,
        raised from the walk, drops the whole index and reports
        ``SEEK_INDEX_DEGRADED``, and so does a block at or past the end of ``source``;
        any other error propagates, as a bug in the hook. A result that is not an
        iterator, a block out of order, a state :class:`BlockStart` refuses, a returned
        size that is not a non-negative ``int``, or a block past that size raises
        ``PluginError``. Default: no blocks."""
        del source
        yield from ()
        return None

    @abstractmethod
    def decompressor(self, call: CodecCall) -> Decompressor:
        """A new decoder for one stream of the data ``call`` describes. archivey calls
        it for each stream, and again when a backward seek starts the decode over."""

    def translate_exception(self, exc: Exception) -> ArchiveyError | None:
        """Map an exception the decoder raises to an archivey exception, usually
        ``CorruptionError``. Return ``None`` to let ``exc`` propagate as it is, with one
        exception: an ``EOFError`` left untranslated becomes ``TruncatedError``, as it
        does for the built-in codecs."""
        return None


def register_codec(handler: type[CodecHandler], *, provider: str | None = None) -> None:
    """Make archivey decode the compression format ``handler`` declares, in this
    process.

    Register before other threads open archives: detection reads the registry
    without the registration lock.

    After the call, the format is read as a single compressed file
    (``ArchiveFormat(ContainerFormat.RAW_STREAM, <stream_format>)``), around a TAR
    (``.tar.<ext>``) and around each sequential format, registered before the call or
    after it. :func:`~archivey.open_stream`, :meth:`ReaderContext.decompress`,
    ``detect_format``, ``format_availability``, the format lists and
    ``format="<extension>"`` all know it. There is no way to remove a registration.

    ``provider`` is the name of the distribution that ships the handler, for
    :attr:`FormatInfo.provider <archivey.detection.FormatInfo.provider>` and
    ``FormatPolicy(providers=)``. Without one, the codec runs only in a call whose
    policy does not restrict providers: no value of ``providers=`` allows it.
    ``"archivey"``, the name of an installed package that adds formats of its own, and
    anything that is not a distribution name are refused.

    Raises ``ArchiveyUsageError`` when the stream format is registered already, when
    its value is a built-in's or another codec's, or when one of its extensions or
    signatures is already another format's.
    """
    # Imported here for the reason given in register_format.
    from archivey.internal.codec_adapter import register_plugin_codec
    from archivey.internal.registry import registration_lock

    with registration_lock():
        register_plugin_codec(handler, provider=provider)


_UNIX_TYPES = {
    0o100000: MemberType.FILE,
    0o040000: MemberType.DIRECTORY,
    0o120000: MemberType.SYMLINK,
}


def unix_member_type(
    mode: int, *, has_data: bool
) -> tuple[MemberType, SpecialFileType | None]:
    """The member type a Unix ``st_mode``'s file-type bits give, and the special file
    they name, for ``ArchiveMember.extra["special_file_type"]``.

    A regular file, a directory and a symlink map to their types, with no special
    file. A device, a FIFO or a socket is ``OTHER``, as in every format archivey
    reads, unless the archive stores data for it (``has_data``): then it is a
    ``FILE`` whose bytes are the content, and the special file still says what the
    mode named. Other type bits, none included, give ``"unknown"`` and the same
    type. Store the special file in ``extra`` whenever it is not ``None``,
    ``"unknown"`` included, as every built-in format does, and report
    ``"unknown"`` as ``MEMBER_TYPE_UNKNOWN`` too.
    """
    check_bool(has_data, call="unix_member_type(has_data=…)")
    member_type = _UNIX_TYPES.get(mode & 0o170000)
    if member_type is not None:
        return member_type, None
    special = special_file_type(mode) or "unknown"
    return (MemberType.FILE if has_data else MemberType.OTHER), special


def is_callback_error(exc: BaseException) -> bool:
    """Whether ``exc`` is the caller's own stop: raised by the caller's
    ``on_source_read``, or by its ``on_diagnostic`` or a log handler while archivey
    delivered a diagnostic.

    A reader that catches archivey's errors to turn them into a result of its own (a
    check that could not run, a damaged block it reports) raises such an exception
    again unchanged: it carries the caller's decision to stop, not news about the
    archive.
    """
    from archivey.internal.streams.callers_source import from_source_callback

    return from_source_callback(exc)


def block_stream(
    size: int, block_size: int, read_block: Callable[[int], bytes | BinaryIO]
) -> BinaryIO:
    """A member stream over a file stored as blocks that each decode on their own.

    The file is ``size`` bytes in blocks of ``block_size``, the last one shorter, as
    SquashFS, CAB, WIM and CSO store them. ``read_block(i)`` returns block ``i``
    decoded: the stream ``ReaderContext.decompress`` gives, or bytes from the plugin's
    own decoder. archivey asks a stream for one byte more than the block, and refuses
    the block if it gets it; a decoder that buffers rounds that ask up to its buffer,
    so a block that decodes to far more costs the block and about one buffer. archivey
    calls ``read_block`` when a read first needs the block and keeps only the block it
    is in, so a seek decodes one block, not the file up to it. A block of another
    length than the file needs there raises ``CorruptionError``. Return the result as
    ``MemberData.stream``.
    """
    return BlockStream(size, block_size, read_block)


def buffered_stream(stream: BinaryIO | io.RawIOBase) -> BinaryIO:
    """``stream`` behind a read buffer, so ``read(n)`` returns ``n`` bytes unless it ends.

    archivey already makes a member stream's short reads whole, without a buffer. This
    is for an :class:`io.RawIOBase` whose reads cost more than a buffer copy, such as
    one call into a library per read. A stream that is already buffered is returned as it
    is; any other object that is not an :class:`io.RawIOBase` raises ``TypeError``.
    Closing the result closes ``stream``. It is an :class:`io.BufferedReader`: a read
    that meets an error raises it at once, and the bytes that read took before the error
    are lost.
    """
    return cast(BinaryIO, ensure_bufferedio(stream, owns=True))


# The most one step of ``ReadStream.readall()`` asks ``read`` for.
_READ_ALL_STEP = 1 << 20


class _StepOfReadAll(int):
    """The ``n`` of a step of ``ReadStream.readall()``. ``read`` then goes to the subclass
    past the kept bytes, which that ``readall()`` is adding to and returns itself."""


_KEEPING_STEP = _StepOfReadAll(_READ_ALL_STEP)


def _sized_reads(read: Callable[[Any, int], bytes]) -> Callable[..., bytes]:
    """``read``, a subclass's own, behind what every ``read`` has to do first, so the
    subclass is called only for 1 byte or more of an open stream."""

    @functools.wraps(read)
    def sized(self: ReadStream, n: int | None = -1, /) -> bytes:
        if type(self).read is not sized:
            # ``super().read(n)`` from a subclass's ``read``, which was asked first.
            return read(self, cast(int, n))
        self._checkClosed()
        if type(n) is _StepOfReadAll:
            return read(self, int(n))
        if n is None or n < 0:
            return self.readall()
        if n == 0:
            return b""
        kept = self._kept
        if kept is not None and kept.owed:
            # What a failed ``readall()`` took comes first.
            return read_keeping(kept, n, functools.partial(read, self), _READ_ALL_STEP)
        return read(self, n)

    return sized


class ReadStream(ReadOnlyIOStream):
    """A read-only stream of your own: subclass it and write ``read(n)``.

    Your ``read`` is called only with ``n`` of 1 or more, on a stream that is not
    closed. It returns up to ``n`` bytes, and ``b""`` only at the end; fewer than
    ``n`` before the end is fine, and archivey asks again for the rest. ``read(-1)``,
    ``read(0)``, ``readall()`` and ``readinto()`` are built on it, and a read of a
    closed stream raises ``ValueError``, so write none of those. When your ``read``
    raises part-way through a read to the end, the bytes read so far are not lost:
    a stream that seeks is put back where the read started, and any other returns
    them first on the next read.

    The stream does not seek unless you write ``seekable()``, ``seek()`` and
    ``tell()`` (:func:`resolve_seek` works out a seek's target). Write ``close()``
    when the stream holds something to release, and call ``super().close()`` in it.
    ``close()`` is also called on a stream whose ``__init__`` raised, so it may read
    only what ``__init__`` had set by then.

    It is an :class:`io.RawIOBase`, so :func:`buffered_stream` and
    ``io.BufferedReader`` take it.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        read = cls.__dict__.get("read")
        if read is not None:
            # Each class's own ``read`` is wrapped once, ``WrapperStream``'s too, so
            # ``super().read(n)`` in a subclass works.
            cls.read = _sized_reads(read)  # type: ignore[method-assign]  # pyrefly: ignore[bad-assignment]  # ty: ignore[invalid-assignment]

    @abstractmethod
    @override
    def read(self, n: int = -1, /) -> bytes:
        """Up to ``n`` bytes; ``b""`` only at the end. The subclass writes it."""
        # Python 3.12 and later refuse to build a subclass without a ``read``.
        # Python 3.11 builds it, and this is what its reads raise.
        raise NotImplementedError(f"{type(self).__name__} has no read()")

    # What a read to the end took before it failed, for a stream that cannot seek
    # back. A class attribute, so a subclass need not call ``__init__``.
    _kept: KeptBytes | None = None

    @override
    def readall(self) -> bytes:
        """Every byte to the end, read in steps through ``read``."""
        self._checkClosed()
        if not self.seekable():
            kept = self._kept
            if kept is None:
                kept = self._kept = KeptBytes()
            return read_keeping(kept, -1, self.read, _KEEPING_STEP)
        start = self.tell()
        chunks = []
        try:
            while chunk := self.read(_READ_ALL_STEP):
                chunks.append(chunk)
        except BaseException:
            self.seek(start)
            raise
        return b"".join(chunks)


class WrapperStream(ReadStream):
    """A stream that changes what another one, ``inner``, returns: subclass it and
    write ``read(n)``, which gets the inner bytes from ``super().read(n)`` or
    :attr:`inner`.

    Your ``read`` follows the rules of :class:`ReadStream`'s, and every read goes
    through it, ``readinto()`` included. ``seek()``, ``tell()`` and ``seekable()`` go to
    ``inner``; override them when the bytes you return are not at the same offsets. When
    your ``read`` keeps state (a checksum, a count, a cipher's position), write
    ``seekable()`` to return ``False``: a seek would show it the same bytes again, and a
    failed read to the end seeks back by itself on a stream that can. ``seek()`` then
    raises ``io.UnsupportedOperation``. The wrapper owns ``inner``: closing it closes
    ``inner``. For a stream that must stay open, pass one whose ``close()`` leaves it
    open, as :func:`prefixed_stream` returns.

    A subclass with an ``__init__`` of its own calls ``super().__init__(inner)``.
    ``close()`` also works when that was not reached.
    """

    inner: BinaryIO | io.RawIOBase
    """The stream this one reads."""

    def __init__(self, inner: BinaryIO | io.RawIOBase) -> None:
        super().__init__()
        self.inner = inner
        # Last: it can raise, and close() needs ``inner``.
        self._seekable = is_seekable(inner)

    @override
    def read(self, n: int = -1, /) -> bytes:
        """Up to ``n`` bytes of ``inner``, as one read of it gives them."""
        return read_blocking(self.inner, n)

    @override
    def readinto(self, b: Any, /) -> int:
        self._checkClosed()
        # Straight into the caller's buffer only while ``read`` is this class's own.
        # A subclass's ``read`` changes or counts the bytes, so it must see them all,
        # and what a failed ``readall()`` kept comes before anything read below.
        kept = self._kept
        if type(self).read is WrapperStream.read and (kept is None or not kept.owed):
            n = try_readinto(self.inner, b)
            if n is not None:
                return n
        return super().readinto(b)

    @override
    def seekable(self) -> bool:
        return getattr(self, "_seekable", False)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        if not self.seekable():
            # A subclass that says it cannot seek is not moved through ``inner``.
            raise io.UnsupportedOperation("seek")
        return self.inner.seek(offset, whence)

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self.inner.tell()

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            # Not set when ``__init__`` raised before it got here.
            inner = getattr(self, "inner", None)
            if inner is not None:
                inner.close()
        finally:
            super().close()


def decoder_stream(
    data: BinaryIO | io.RawIOBase, decompressor: Decompressor
) -> BinaryIO:
    """A member stream of what your own decoder makes of ``data``, the stored bytes.

    ``decompressor`` is a :class:`Decompressor`, driven as that class says: fed from
    ``data`` while it ``needs_input``, told with ``end_input()``, when it has one,
    that ``data`` ended, and read until ``eof``. ``data`` that ends before ``eof``
    raises ``TruncatedError``; what the decompressor raises passes through, for your
    ``translate_exception``, and every later read raises it again: the bytes it was
    given are gone, so decoding on would skip them. A sized read that decoded some
    bytes before either error returns them, and the next read raises, except for a
    ``StreamChecksumError``, which raises at once unless the caller reads at
    ``recover_partial_data="all"``. After an interrupt
    (``KeyboardInterrupt``) or a ``MemoryError`` anywhere in a read, every later
    read raises ``ArchiveyUsageError`` instead. Bytes of ``data`` after the
    stream's end are not read back out of the decompressor.

    A read decodes no more output than it returns, so a probe that reads a header's
    worth and stops pays for those bytes only. It returns ``n`` bytes unless the
    stream ends. The stream is forward only. Closing it closes ``data``, and calls
    the decompressor's ``close()`` when it has one.

    It takes no options. A size bound is not needed: archivey holds a member to its
    listed size and to the caller's limits. Input is read 64 KiB at a time; ``data``
    is the member's stored bytes and nothing else (a :meth:`ReaderSource.view`), so
    reading ahead in it costs nothing. To change the stored bytes first (decrypt
    them), pass a :class:`WrapperStream` over them as ``data``. When callers read a
    few bytes at a time and each call into the decoder is slow, put
    :func:`buffered_stream` around the result, but not when the stream checks a
    checksum or can meet damage: the buffer loses the bytes of a read that meets an
    error, and those a failed check returns at ``recover_partial_data="all"``.
    """
    return cast(BinaryIO, DecoderStream(data, decompressor))


def read_at_stream(read_at: Callable[[int, int], bytes], size: int) -> BinaryIO:
    """A seekable stream of ``size`` bytes over ``read_at(offset, n)``, which returns
    up to ``n`` bytes from ``offset``: :meth:`ReaderSource.read_at`, or a function
    of your own over data that is not one run of the archive (a table of extents).

    A ``read_at`` that returns fewer bytes than asked is asked again for the rest,
    and ``b""`` from it ends the read; more bytes than asked is a fault in ``read_at``
    and raises. Nothing is asked for past ``size``. The stream
    holds nothing open, so closing it closes nothing else. It is an
    :class:`io.RawIOBase`, so ``io.BufferedReader`` takes it. ``size`` below 0 raises
    ``ValueError``.
    """
    if size < 0:
        raise ValueError(f"read_at_stream() takes a size of 0 or more, got {size}")
    return cast(BinaryIO, ReadAtStream(read_at, size))


def prefixed_stream(
    head: bytes,
    stream: BinaryIO | io.RawIOBase | ForwardStream,
    *,
    close_stream: bool = False,
) -> BinaryIO:
    """``head``, the bytes already read from ``stream``, then the rest of it: the
    whole data again, for a reader that needs it from the start, after you read its
    first bytes to tell what it is.

    The result reads forward only. Once ``head`` is used up, each read is one read of
    ``stream`` (its ``read1`` when it has one), so it can be shorter than asked before
    the end, and the bytes ahead of a cut are handed on before the cut is met.

    Closing the result leaves ``stream`` open, so you can read what the other reader
    left, or check a checksum over all of it. Pass ``close_stream=True`` to close
    ``stream`` with it, when nothing else reads it afterwards; a
    :class:`ForwardStream` has no ``close()`` and raises ``TypeError`` then.
    """
    check_bool(close_stream, call="prefixed_stream(close_stream=…)")
    close = None
    if close_stream:
        close = getattr(stream, "close", None)
        if close is None:
            raise TypeError(
                f"prefixed_stream(close_stream=True) needs a stream with a close(), "
                f"not {type(stream).__name__}"
            )
    return cast(BinaryIO, PrefixedStream(bytes(head), stream, close=close))


def resolve_seek(offset: int, whence: int, *, pos: int, end: Callable[[], int]) -> int:
    """The position a ``seek(offset, whence)`` asks for, by the rules of
    ``io.BytesIO``: what a seekable stream of your own stores and returns from
    ``seek()``.

    ``pos`` is the stream's position now, used for ``SEEK_CUR``. ``end`` returns its
    size and is called only for ``SEEK_END``, so a size that is costly to find is
    found only when asked for. A target before the start is 0 for ``SEEK_CUR`` and
    ``SEEK_END``; a negative offset with ``SEEK_SET`` and an unknown ``whence`` raise
    ``ValueError``, and an offset or ``whence`` that is not an integer raises
    ``TypeError``. A target past the end is returned as it is: reads there return
    nothing.
    """
    return _resolve_seek(offset, whence, pos=pos, end=end)


def __getattr__(name: str) -> object:
    """Serve ``FormatReader``, which was public in 0.7.0, with a warning at the caller's
    line (PEP 562).

    A manifest that asks for interface 1 is accepted for as long as the major is 1, so a
    name of that interface keeps importing until then. Delete this when the major of
    ``API_VERSION`` goes up."""
    if name != "FormatReader":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    warnings.warn(
        "archivey.formats.FormatReader is deprecated. Use IndexedReader or "
        "SequentialReader.",
        DeprecationWarning,
        stacklevel=2,
    )
    return _FormatReader


def _bind_policy_hint() -> None:
    """Bind ``IndexedFormatHandler`` where :class:`~archivey.FormatPolicy` is
    defined.

    ``FormatPolicy.replace`` is annotated with it, but that module cannot import this
    one (this module imports the config, which imports the policy), so it names it only
    under ``TYPE_CHECKING``. Binding it here lets ``typing.get_type_hints`` resolve the
    policy's hints once the plugin API has loaded.
    """
    from archivey import format_policy

    format_policy.IndexedFormatHandler = IndexedFormatHandler


_bind_policy_hint()
del _bind_policy_hint
