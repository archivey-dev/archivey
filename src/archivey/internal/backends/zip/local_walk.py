"""Walk a ZIP's local headers from the start, for the members a directory does not list.

A ZIP is laid out so that its local headers can be followed from the first one::

    [ stub? ]
    [ local file header · data · data descriptor? ] × n   # PK\\x03\\x04, PK\\x07\\x08
    [ bytes before the directory? ]                       # an APK signing block
    [ central directory header ] × n                      # PK\\x01\\x02
    [ ZIP64 end record · ZIP64 locator ]?                 # PK\\x06\\x06, PK\\x06\\x07
    [ end of central directory record · comment ]         # PK\\x05\\x06

The reader lists members from the directory. It walks the local headers when it finds
no end record it can use, when the end record may be behind more trailing bytes than its
search covers, or when the directory is damaged part way
(``ZipReader._walk_local_headers``). ``ZipPipeReader`` reads a source that cannot seek
by the same walk. :class:`LocalHeaderWalk` makes it:
:meth:`LocalHeaderWalk.next_entry` returns one :class:`LocalEntry` per member, in file
order, and :meth:`LocalHeaderWalk.skip_member` moves past its data without decoding it.

Where a member's data ends
(``openspec/changes/archive/2026-10-30-native-zip-reader/design.md``):

- Bit 3 clear: the local header's ``compressed_size`` bytes.
- Bit 3 and STORED: a scan for a descriptor, with or without its ``PK\\x07\\x08``,
  whose CRC and compressed size match the bytes since the data start and which a ZIP
  signature follows. A descriptor with one damaged field still ends the data
  (:func:`match_damaged_descriptor`), so one damaged byte fails that member alone.
- Bit 3 and any other method, or encrypted: the same scan, but the CRC covers other
  bytes than the stored ones (the plaintext, the decoded data), so only the size and
  the signature after the descriptor are matched. No codec runs and no key is needed.

Like ``zip.parser``, this module decodes no name, runs no codec and emits no
diagnostic. Damage raises ``CorruptionError``, a source that ends early
``TruncatedError``. The caller stamps archive and member context.
"""

from __future__ import annotations

import io
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import BinaryIO, NoReturn

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    TruncatedError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.zip.detect import (
    LOCAL_HEADER_SIGNATURE,
    LOCAL_HEADER_SIZE,
    validate_zip_local_header,
)
from archivey.internal.backends.zip.extras import _ZIP_EXTRA_ZIP64, iter_extra_fields
from archivey.internal.backends.zip.methods import (
    _METHOD_STORED,
    _ZIP_MASK_ENCRYPTED,
    _ZIP_MASK_USE_DATA_DESCRIPTOR,
)
from archivey.internal.backends.zip.parser import (
    ARCHIVE_EXTRA_DATA_SIGNATURE,
    CENTRAL_HEADER_SIGNATURE,
    DIGITAL_SIGNATURE_SIGNATURE,
    EOCD_SIGNATURE,
    EOCD_SIZE,
    STRONG_ENCRYPTED_DIRECTORY_MSG,
    ZIP64_EOCD_SIGNATURE,
    ZIP64_LOCATOR_SIGNATURE,
    LocalHeader,
    ReadAt,
    local_header_from,
    local_header_variable_length,
    local_stored_sizes,
    local_zip64_sizes,
    read_local_header,
    truncated_local_header,
)
from archivey.internal.caller_stop import refusal_after_interrupt
from archivey.internal.sfx import (
    LAYOUT_PREFIX,
    SFX_MAX,
    VALIDATOR_PEEK_MAX,
    HitOutcome,
    cut_signature_error,
    executable_layout,
    is_cut_signature,
)
from archivey.internal.streams.streamtools.binaryio import read_exact

DATA_DESCRIPTOR_SIGNATURE = b"PK\x07\x08"

# The most bytes, header and data, a forward walk reads ahead to confirm a local
# header whose signature is damaged: the span a TAR pipe holds for the same question
# (tar.walk_stream.FORWARD_HOLD; maintainer, 2026-11-21).
_DAMAGED_HEADER_HOLD = 4 << 20

_ZIP64_RECORD = "ZIP64 end of central directory record"
_END_RECORD = "ZIP end of central directory record"
_U16_MAX = 0xFFFF

# What may follow a member's data descriptor: the next member, the directory, the end
# records when the directory is empty or missing, or the record PKWARE Strong Encryption
# writes in front of an encrypted directory. Bytes before the directory that are
# neither (an APK signing block) are not a descriptor's successor.
_AFTER_MEMBER = frozenset(
    {
        LOCAL_HEADER_SIGNATURE,
        CENTRAL_HEADER_SIGNATURE,
        ZIP64_EOCD_SIGNATURE,
        EOCD_SIGNATURE,
        ARCHIVE_EXTRA_DATA_SIGNATURE,
    }
)
# What the bytes after the last member may start with: the directory, the end records
# of an archive with no entries, or the record PKWARE Strong Encryption writes in front
# of an encrypted directory. Anything else is no ZIP structure.
_DIRECTORY_STARTS = _AFTER_MEMBER - {LOCAL_HEADER_SIGNATURE}
# What the end record is stepped to from, right after the members
# (``step_over_directory``).
_STEPPED_OVER = frozenset(
    {
        CENTRAL_HEADER_SIGNATURE,
        DIGITAL_SIGNATURE_SIGNATURE,
        ZIP64_EOCD_SIGNATURE,
        ZIP64_LOCATOR_SIGNATURE,
        EOCD_SIGNATURE,
    }
)
# What may open a stream without a stub in front: the same set as after a member.
_OPENS_STREAM = _AFTER_MEMBER
# The longest data descriptor, plus the signature after it: signature, CRC, two 8-byte
# sizes, next signature.
_DESCRIPTOR_LOOKAHEAD = 4 + 4 + 8 + 8 + 4
# Each descriptor shape's length (signature or none, 4- or 8-byte sizes), longest
# first: a scan that knows where one ends tries them from the earliest start. The
# order is policy: when two shapes fit, the member ends earlier, as a planted prefix
# descriptor ends it, and the walk then reads on from inside the member's data. From a
# pipe the index at the end contradicts that. From a file nothing checks it, and a
# listing shows it only where it takes members from the walk: a ZIP with no end record
# that can be used, and the members past a directory damaged part way.
_DESCRIPTOR_LENGTHS = (24, 20, 16, 12)
_DESCRIPTOR_LONGEST = _DESCRIPTOR_LENGTHS[0]
_U32_MAX = (1 << 32) - 1
_U64_MAX = (1 << 64) - 1
# ``_DescriptorScan._size_fits``'s probes, as (offset from the shape's start, width):
# the compressed size without a signature, then with one (or a damaged one), each
# 4 then 8 bytes wide; then for STORED data the uncompressed size without a
# signature, and with one when one is there.
_ENCRYPTED_PROBES = ((4, 4), (4, 8))
_ENCRYPTED_PROBES_SIGNED = (*_ENCRYPTED_PROBES, (8, 4), (8, 8))
_STORED_PROBES = (*_ENCRYPTED_PROBES_SIGNED, (8, 4), (12, 8))
_STORED_PROBES_SIGNED = (*_STORED_PROBES, (12, 4), (16, 8))
# Forward reads are made in pieces of this size.
_READ_CHUNK = 1 << 16
# The first read ahead into a bit-3 member's data, whose end the walk does not know
# yet (``_DescriptorScan._pull``). Small, since what a member reads past its end is
# read again for the next header, so a tiny member costs about its own bytes; large
# enough that the descriptor scan, which holds back ``_DESCRIPTOR_LOOKAHEAD`` bytes,
# hands most of a first step out. Each step that comes back full doubles the next, up
# to the size the caller asks for, ``_READ_CHUNK`` for the walk's own reads.
_READ_AHEAD_FIRST = 256
# The end record and its comment, the longest tail a stream can end with after the
# directory: kept by the descriptor scan to tell a whole archive after the member
# (no descriptor matched, damage) from a stream cut
# inside the member.
_TAIL_KEEP = (1 << 16) + EOCD_SIZE


class ForwardSource:
    """A stream read forward only, with bytes put back in front of it.

    :attr:`offset` is the position of the next byte :meth:`read` returns, counted from
    the start of the stream: reading moves it forward,
    :meth:`unread` moves it back.

    A read that an interrupt stops may have taken bytes that nobody counted, so every
    later read is refused (:meth:`stopped_by`): reading on from the wrong place would
    report a sound archive as damaged.
    """

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._pending = bytearray()
        self.offset = 0
        self._refused: Exception | None = None

    def stopped_by(self, exc: BaseException) -> None:
        """Note that ``exc`` stopped a read of this stream, or of a layer over it that
        keeps its own count of the bytes."""
        if self._refused is None:
            self._refused = refusal_after_interrupt(exc)

    def check_count(self) -> None:
        """Raise the refusal of an earlier read that an interrupt stopped, if any."""
        if self._refused is not None:
            raise self._refused.with_traceback(None)

    def read(self, n: int) -> bytes:
        """Up to ``n`` bytes; fewer only at the end of the stream."""
        self.check_count()
        if n <= 0:
            return b""
        try:
            if self._pending:
                out = bytes(self._pending[:n])
                if len(out) < n:
                    out += read_exact(self._stream, n - len(out))
                del self._pending[:n]
            else:
                out = read_exact(self._stream, n)
            self.offset += len(out)
            return out
        except BaseException as exc:
            self.stopped_by(exc)
            raise

    def unread(self, data: bytes | bytearray | memoryview) -> None:
        """Put ``data``, the bytes most recently read, back in front of the stream."""
        if data:
            self._pending[0:0] = data
            self.offset -= len(data)

    def peek(self, n: int) -> bytes:
        """Up to ``n`` bytes, left in front of the stream."""
        data = self.read(n)
        self.unread(data)
        return data

    def skip(self, n: int) -> int:
        """Move past ``n`` bytes; returns how many there were before the end.

        A stream that can seek is seeked; any other is read.
        """
        skipped = 0
        if self._pending:
            skipped = len(self.read(min(n, len(self._pending))))
        if skipped < n and self._stream.seekable():
            here = self._stream.tell()
            end = self._stream.seek(0, io.SEEK_END)
            target = min(here + n - skipped, end)
            self._stream.seek(target)
            skipped += max(target - here, 0)
            self.offset += max(target - here, 0)
            return skipped
        while skipped < n:
            got = len(self.read(min(n - skipped, _READ_CHUNK)))
            if not got:
                break
            skipped += got
        return skipped


@dataclass(frozen=True, slots=True)
class LocalEntry:
    """One local header met by the walk over the local headers."""

    #: Position in file order, from 0.
    index: int
    #: Stream offset of the header's signature: what a central entry's offset names.
    offset: int
    #: The header. ``data_start`` is a stream offset, and the sizes have the ZIP64
    #: extra field applied.
    header: LocalHeader
    #: The header carries a ZIP64 extra field, so a data descriptor's sizes are 8
    #: bytes wide (APPNOTE 4.3.9.2).
    zip64: bool
    #: The header's signature is damaged, and the walk went past it by its sizes
    #: (:meth:`LocalHeaderWalk._follow_damaged_signature`). A read of its data fails.
    damaged_signature: bool = False

    @property
    def deferred(self) -> bool:
        """Bit 3: the CRC and sizes are in a data descriptor after the data."""
        return bool(self.header.flags & _ZIP_MASK_USE_DATA_DESCRIPTOR)


@dataclass(frozen=True, slots=True)
class DataDescriptor:
    """The CRC and sizes written after a bit-3 member's data."""

    crc: int
    #: The full compressed size: a 4-byte shape matched it modulo 2**32.
    compressed_size: int
    #: The full uncompressed size when the caller supplied it to match against;
    #: otherwise as stored, so modulo 2**32 for a 4-byte shape.
    file_size: int
    #: The bytes it occupies, the signature included when it has one.
    length: int
    #: How many bytes the pass measured before it, the size a sound one states.
    #: Differs from ``compressed_size`` when that is the damaged field
    #: (:func:`match_damaged_descriptor`).
    measured: int


def _has_zip64_extra(extra: bytes) -> bool:
    return any(field.tag == _ZIP_EXTRA_ZIP64 for field in iter_extra_fields(extra))


def match_descriptor(
    buffer: bytes | bytearray,
    pos: int,
    *,
    compressed_size: int,
    crc: int | None,
    file_size: int | None,
    zip64: bool,
    at_end: bool,
) -> DataDescriptor | None:
    """The data descriptor at ``buffer[pos:]``, or ``None`` when none fits there.

    Four shapes are tried, signature or none, 4- or 8-byte sizes, those the local
    header promises first (8-byte when it has a ZIP64 extra field; Java writes 8-byte
    sizes for a member past 4 GiB without one). A shape fits when its compressed size
    is ``compressed_size`` (modulo 2**32 for 4-byte sizes), its CRC is ``crc`` and its
    uncompressed size ``file_size`` when those are known, and a ZIP signature follows
    it, or the end of the input when ``at_end``. ``buffer`` must hold the
    longest shape and the signature after it (``_DESCRIPTOR_LOOKAHEAD`` bytes) unless
    it ends there. :func:`match_damaged_descriptor` is the fallback for a shape with
    one damaged field.
    """
    widths = (8, 4) if zip64 else (4, 8)
    for width in widths:
        for signed in (True, False):
            at = pos
            if signed:
                if buffer[at : at + 4] != DATA_DESCRIPTOR_SIGNATURE:
                    continue
                at += 4
            body_len = 4 + 2 * width
            if len(buffer) < at + body_len:
                continue
            got_crc = int.from_bytes(buffer[at : at + 4], "little")
            got_csize = int.from_bytes(buffer[at + 4 : at + 4 + width], "little")
            got_usize = int.from_bytes(buffer[at + 4 + width : at + body_len], "little")
            mask = (1 << (8 * width)) - 1
            if got_csize != compressed_size & mask:
                continue
            if crc is not None and got_crc != crc:
                continue
            if file_size is not None and got_usize != file_size & mask:
                continue
            end = at + body_len
            following = bytes(buffer[end : end + 4])
            if following not in _AFTER_MEMBER and not (at_end and not following):
                continue
            # A 4-byte shape matched modulo 2**32: give back the full sizes the caller
            # supplied. An uncompressed size it did not supply stays as stored.
            return DataDescriptor(
                crc=got_crc,
                compressed_size=compressed_size if width == 4 else got_csize,
                file_size=file_size
                if width == 4 and file_size is not None
                else got_usize,
                length=end - pos,
                measured=compressed_size,
            )
    return None


def match_damaged_descriptor(
    buffer: bytes | bytearray,
    pos: int,
    *,
    compressed_size: int,
    crc: int | None,
    file_size: int | None,
    zip64: bool,
    at_end: bool,
) -> DataDescriptor | None:
    """The data descriptor at ``buffer[pos:]`` when one damaged field is all that
    stops :func:`match_descriptor` from taking it, or ``None``.

    The shapes and the ZIP signature after them are those of :func:`match_descriptor`.
    A shape without its signature is taken when two of its three fields agree with
    what the caller knows (its compressed size is ``compressed_size``, its CRC
    ``crc``, its uncompressed size ``file_size``; an unknown one never agrees). One
    with its signature is taken when its compressed size agrees, or two of the
    fields do; and with its signature damaged, when all three do. So one damaged
    byte, in the data or in the descriptor, still ends the member where it ends.
    Damage in the data or in a descriptor field is left to the read of that member,
    which checks its CRC and size. A damaged signature whose three
    fields all agree fails nothing, as the file read, which does not read the
    descriptor, reads the member cleanly too (DR-5).

    The thresholds keep the same amount of evidence for each shape. The signature is
    itself a 32-bit match, so with it the compressed size alone places the shape.
    Without a signature, two agreeing fields stand in for those 32 bits. Four bytes that
    are nearly the signature but not it are evidence against the shape, so then all
    three fields must agree.

    The fields are returned as stored, except that a 4-byte size that agrees gives
    back the full value the caller supplied.
    """
    widths = (8, 4) if zip64 else (4, 8)
    signed_here = buffer[pos : pos + 4] == DATA_DESCRIPTOR_SIGNATURE
    for width in widths:
        # How many bytes come before the fields: a signature, one damaged, or none.
        for lead in (4, 0):
            at = pos + lead
            end = at + 4 + 2 * width
            if len(buffer) < end:
                continue
            following = bytes(buffer[end : end + 4])
            if following not in _AFTER_MEMBER and not (at_end and not following):
                continue
            mask = (1 << (8 * width)) - 1
            got_crc = int.from_bytes(buffer[at : at + 4], "little")
            got_csize = int.from_bytes(buffer[at + 4 : at + 4 + width], "little")
            got_usize = int.from_bytes(buffer[at + 4 + width : end], "little")
            csize_ok = got_csize == compressed_size & mask
            crc_ok = crc is not None and got_crc == crc
            usize_ok = file_size is not None and got_usize == file_size & mask
            agree = csize_ok + crc_ok + usize_ok
            if not lead:
                taken = agree >= 2
            elif signed_here:
                taken = csize_ok or agree >= 2
            else:
                taken = agree == 3
            if not taken:
                continue
            return DataDescriptor(
                crc=got_crc,
                compressed_size=compressed_size if csize_ok else got_csize,
                file_size=file_size
                if usize_ok and file_size is not None
                else got_usize,
                length=end - pos,
                measured=compressed_size,
            )
    return None


def _next_signature(buf: bytes | bytearray, at: int) -> int:
    """Where the next signature that may follow a descriptor starts, or -1."""
    while (at := buf.find(b"PK", at)) >= 0:
        if bytes(buf[at : at + 4]) in _AFTER_MEMBER:
            return at
        at += 1
    return -1


class DescriptorScan:
    """Finds where a bit-3 member's data ends by a scan for its data descriptor, on
    the bytes as stored, from the data's start.

    The scan holds only the bytes a descriptor may still start in, and leaves the
    source right after the descriptor. ``check_crc`` is false when the descriptor's CRC
    covers bytes other than these (the plaintext, the decoded data): the scan then
    matches the compressed size and the signature after the descriptor only.
    """

    def __init__(
        self, source: ForwardSource, entry: LocalEntry, *, check_crc: bool
    ) -> None:
        self._source = source
        self._entry = entry
        self._check_crc = check_crc
        self._ahead = _READ_AHEAD_FIRST
        self._buf = bytearray()
        # How many of the data's bytes came before ``_buf``, and their CRC (kept only
        # under ``check_crc``).
        self._passed = 0
        self._crc = 0
        # The CRC of the data's first ``_scan_crc_end`` bytes, as ``_find_end`` last
        # computed it.
        self._scan_crc = 0
        self._scan_crc_end = 0
        self._eof = False
        # Where the next search for a signature after a descriptor starts in ``_buf``.
        self._search_from = 0
        # The bytes read from the stream most recently, for the end-of-stream verdict.
        self._tail = bytearray()
        #: The member's descriptor, once its data has been read to the end.
        self.descriptor: DataDescriptor | None = None

    def run(self) -> DataDescriptor:
        """Move past the data and return the member's descriptor. Raises
        ``TruncatedError`` or ``CorruptionError`` when the source ends with none
        found."""
        while self.next_piece():
            pass
        assert self.descriptor is not None
        return self.descriptor

    def next_piece(self) -> bytes:
        """The data's next bytes, or ``b""`` at its end, with :attr:`descriptor` set.
        Raises as :meth:`run` does."""
        while self.descriptor is None:
            found = self._find_end()
            if found is not None:
                pos, self.descriptor = found
                piece = bytes(self._buf[:pos])
                self._source.unread(self._buf[pos + self.descriptor.length :])
                self._buf.clear()
                return piece
            if self._eof:
                self._raise_no_descriptor()
            # No descriptor starts in these: the signature after it would be in.
            clear = max(len(self._buf) - _DESCRIPTOR_LOOKAHEAD + 1, 0)
            piece = bytes(self._buf[:clear])
            self._pass(clear)
            self._pull()
            if piece:
                return piece
        return b""

    def _pass(self, n: int) -> None:
        if self._check_crc:
            self._crc = zlib.crc32(self._buf[:n], self._crc)
        del self._buf[:n]
        self._passed += n
        self._search_from = max(self._search_from - n, 0)

    def _pull(self) -> None:
        """Read more of the stream into ``_buf``.

        What is read past the descriptor is put back for the next header and read
        again, so the first read asks for :data:`_READ_AHEAD_FIRST` bytes and each
        one that got all it asked for doubles the next, up to :data:`_READ_CHUNK`. A
        member then reads past its end by about its own length at most: many small
        bit-3 members cost about their own bytes, not a read size each.
        """
        want = min(_READ_CHUNK, self._ahead)
        data = self._source.read(want)
        if not data:
            self._eof = True
            return
        if want == self._ahead and len(data) == want:
            self._ahead *= 2
        self._buf += data
        self._tail += data
        if len(self._tail) > _TAIL_KEEP:
            del self._tail[: len(self._tail) - _TAIL_KEEP]

    def _find_end(self) -> tuple[int, DataDescriptor] | None:
        """The descriptor in what ``_buf`` holds, with its position, or ``None``.

        A descriptor is followed by a ZIP signature (or the end of the stream), so
        the scan looks for those and tries each descriptor shape ending there:
        signed or not (APPNOTE 4.3.9.3 makes ``PK\\x07\\x08`` optional), 4- or
        8-byte sizes. A shape is taken when its compressed size is the length of the
        data before it, and its CRC that data's when ``check_crc``; then, when no
        shape ending at that signature matches whole, one with a single damaged field
        (:func:`match_damaged_descriptor`), so damaged data or a damaged descriptor
        fails the member alone instead of hiding where it ends. That fallback runs
        under ``check_crc`` only: without the CRC and the uncompressed size, the
        compressed size is the only field left to agree, and "one damaged field"
        would place a descriptor on a single 32-bit coincidence. Without the CRC,
        a false match takes a signature and a size that happen to fit, planted or by
        accident: the member then ends early, and the walk reads on from inside its
        data, unless the caller has the member's decoder confirm the end first
        (``ZipPipeReader._reach_end``).

        The CRC runs on from one candidate to the next, so a buffer full of planted
        signatures costs one pass, and it is computed only for a candidate whose
        compressed size (or, under ``check_crc``, uncompressed size) already fits.
        """
        buf = self._buf
        # The CRC of the data up to ``buf[crc_at]``, carried over from the last call
        # while those bytes are still in ``buf``: the scan runs over bytes pulled in
        # small steps, and starting it again at ``buf[0]`` each step would cost a pass
        # over the whole buffer per step. It stays behind every later candidate: a
        # call that runs out leaves ``_search_from`` at ``len(buf) - 3``, and a
        # signature needs four bytes, so its last ``earliest`` is behind the start of
        # the next call's first candidate.
        crc = self._crc  # of the bytes passed, then buf[:crc_at]
        crc_at = 0
        if self._scan_crc_end > self._passed:
            crc = self._scan_crc
            crc_at = self._scan_crc_end - self._passed
        at = self._search_from
        try:
            while True:
                after = _next_signature(buf, at)
                if after < 0:
                    # A signature can still start in the last three bytes.
                    self._search_from = max(len(buf) - 3, 0)
                    if not self._eof:
                        return None
                    after = len(buf)  # the stream ends after the descriptor
                # This candidate's shapes and every later one's start at or past here.
                earliest = after - _DESCRIPTOR_LONGEST
                fitting: list[tuple[int, int | None]] = []
                for length in _DESCRIPTOR_LENGTHS:
                    pos = after - length
                    if pos < 0:
                        continue
                    size = self._passed + pos
                    if not self._size_fits(buf, pos, size, stored=self._check_crc):
                        continue
                    expect_crc = None
                    if self._check_crc:
                        if earliest > crc_at:
                            crc = zlib.crc32(buf[crc_at:earliest], crc)
                            crc_at = earliest
                        # An empty slice would give a longer prefix's CRC.
                        assert crc_at <= pos
                        expect_crc = zlib.crc32(buf[crc_at:pos], crc)
                    fitting.append((pos, expect_crc))
                for pos, expect_crc in fitting:
                    size = self._passed + pos
                    descriptor = match_descriptor(
                        buf,
                        pos,
                        compressed_size=size,
                        crc=expect_crc,
                        # STORED: both sizes are the data's length, unless encryption
                        # added its header to the compressed one.
                        file_size=size if self._check_crc else None,
                        zip64=self._entry.zip64,
                        at_end=self._eof,
                    )
                    if descriptor is not None:
                        return pos, descriptor
                for pos, expect_crc in fitting if self._check_crc else ():
                    # No shape here matches whole: one damaged field (a byte of the data
                    # changes the CRC) still ends the member here, and the read's CRC
                    # check fails it alone. Only under ``check_crc``: see the docstring.
                    size = self._passed + pos
                    descriptor = match_damaged_descriptor(
                        buf,
                        pos,
                        compressed_size=size,
                        crc=expect_crc,
                        file_size=size,
                        zip64=self._entry.zip64,
                        at_end=self._eof,
                    )
                    if descriptor is not None:
                        return pos, descriptor
                if after >= len(buf):
                    return None
                at = after + 1
        finally:
            self._scan_crc = crc
            self._scan_crc_end = self._passed + crc_at

    @staticmethod
    def _size_fits(buf: bytearray, pos: int, length: int, *, stored: bool) -> bool:
        """A descriptor at ``pos`` could state ``length``: the cheap test that comes
        before a CRC, and the scan's cost per candidate on signature-dense data.

        Each shape fixes the offset and width of its two sizes, so this probes
        those, the compressed sizes first (all a scan without ``stored`` needs):
        without a signature, then with one or one damaged. For unencrypted STORED
        data (``stored``) the uncompressed size is the same length, so a descriptor
        whose compressed size is the damaged field is still a candidate: then the
        uncompressed sizes without a signature, and with one when it is there (a
        damaged one needs all three fields, so its compressed size fits). At most
        eight probes.
        """
        signed = buf[pos : pos + 4] == DATA_DESCRIPTOR_SIGNATURE
        if stored:
            probes = _STORED_PROBES_SIGNED if signed else _STORED_PROBES
        else:
            probes = _ENCRYPTED_PROBES_SIGNED if signed else _ENCRYPTED_PROBES
        as4 = (length & _U32_MAX).to_bytes(4, "little")
        as8 = (length & _U64_MAX).to_bytes(8, "little")
        for offset, width in probes:
            at = pos + offset
            if buf[at : at + width] == (as4 if width == 4 else as8):
                return True
        return False

    def _raise_no_descriptor(self) -> NoReturn:
        name = f"member #{self._entry.index}"
        if EOCD_SIGNATURE in self._tail:
            raise CorruptionError(
                f"ZIP {name} defers its sizes to a data descriptor, and none matches "
                "its data with a ZIP signature after it, so where its data ends is "
                "unknown"
            )
        raise TruncatedError(
            f"ZIP stream ends inside {name}'s data, before its data descriptor"
        )


class LocalHeaderWalk:
    """Read a ZIP's local headers from the start of ``stream``, which holds the whole
    archive, one member after the other.

    When the stream starts with no ZIP record :meth:`next_entry` handles (a
    self-extractor stub nobody skipped), it scans for the first local header within
    :data:`~archivey.internal.sfx.SFX_MAX` bytes, with the detector's local-header
    validator.
    """

    def __init__(self, stream: BinaryIO) -> None:
        self.source = ForwardSource(stream)
        self._started = False
        self._index = 0

    def next_entry(self) -> LocalEntry | None:
        """The next local entry, or ``None`` once something other than a local header
        follows: the directory, the end records, or bytes that are neither.

        Call it at the start, then after :meth:`skip_member` on the entry it returned.
        Raises ``TruncatedError`` when the stream ends where a header should be, and
        ``CorruptionError`` for a stream with no local header or end record in reach.
        """
        if not self._started:
            self._started = True
            self._start()
        sig = self.source.peek(4)
        if sig == LOCAL_HEADER_SIGNATURE:
            return self._read_local_header()
        if not sig:
            raise TruncatedError(
                f"ZIP stream ends after {self._index} members, before the central "
                "directory"
            )
        if len(sig) < 4:
            raise TruncatedError(
                f"ZIP stream ends {len(sig)} bytes {self.where()}, before the "
                "central directory"
            )
        if self._index and sig not in _DIRECTORY_STARTS:
            return self._follow_damaged_signature()
        return None

    def _follow_damaged_signature(self) -> LocalEntry | None:
        """The local header at the current position when its signature is the only
        thing wrong with it, else ``None`` (the walk stops there, as before).

        Salvage step 2 (maintainer, 2026-11-07): a damaged header is followed by its
        sizes when the next header confirms them, as for RAR and TAR. A local header
        has no checksum of its own, so the other 26 bytes must pass the checks the
        detector makes on a local header, its sizes must be in the header (bit 3
        clear), and the four bytes where its data ends must be a ZIP signature that
        may follow a member (the next local header, the directory, the end records).
        A read of the member fails on the signature (``Bad magic number for file
        header``), as it does when the directory lists it, and the walk goes on to the
        members after it. The walk looks no further ahead than
        :data:`_DAMAGED_HEADER_HOLD`.
        """
        head = self.source.peek(LOCAL_HEADER_SIZE)
        if len(head) < LOCAL_HEADER_SIZE:
            return None
        fixed = LOCAL_HEADER_SIGNATURE + head[4:]
        variable_len = local_header_variable_length(fixed)
        whole = self.source.peek(LOCAL_HEADER_SIZE + variable_len)

        def peek_more(n: int) -> bytes:
            return (fixed + whole[LOCAL_HEADER_SIZE:])[:n]

        if validate_zip_local_header(peek_more, None) is not HitOutcome.VALID:
            return None
        if struct.unpack_from("<H", fixed, 6)[0] & _ZIP_MASK_USE_DATA_DESCRIPTOR:
            return None
        compressed, size = local_zip64_sizes(
            whole[LOCAL_HEADER_SIZE + struct.unpack_from("<H", fixed, 26)[0] :],
            *local_stored_sizes(fixed),
        )
        # Either size deferred to a ZIP64 field that does not hold it would make
        # _read_local_header raise and end the pass; the old path goes on instead.
        if compressed is None or size is None:
            return None
        end = LOCAL_HEADER_SIZE + variable_len + compressed
        if end > _DAMAGED_HEADER_HOLD:
            return None
        after = self.source.peek(end + 4)[end:]
        if after not in _AFTER_MEMBER:
            return None
        # Swap the damaged signature for PK\3\4 in the pushback buffer on purpose,
        # so the header parses as usual; damaged_signature records the swap.
        self.source.read(4)
        self.source.unread(fixed[:4])
        return replace(self._read_local_header(), damaged_signature=True)

    def where(self) -> str:
        """Where the walk is, for a message: after which member, if any."""
        if self._index == 0:
            return "before the first local header"
        return f"after member #{self._index - 1}"

    def _start(self) -> None:
        """Scan past a stub to the first ZIP record, and refuse a stream with none in
        reach or one cut inside its first signature."""
        # Anything next_entry knows how to handle opens the stream: a local header, the
        # directory or end records of an archive whose members are gone, or the Strong
        # Encryption record it names. Only other bytes are a stub to scan past.
        sig = self.source.peek(4)
        if sig in _OPENS_STREAM:
            return
        # A source that ends inside the signature it starts with was cut short, not
        # a stub to scan past.
        if is_cut_signature(sig, _OPENS_STREAM):
            raise cut_signature_error("ZIP", len(sig))
        window = self._scan_for_local_header()
        if window is None:
            return
        # No local header, but the stream ends within the window and an end
        # record's signature lies where the end record of an archive ending it
        # would: in the last ``EOCD_SIZE`` bytes plus the longest comment. That is
        # an empty archive, or one whose members are gone, behind a stub: the walk
        # ends with no member. A stub that runs past the window keeps the
        # error below, whatever signatures it holds.
        if (
            not self.source.peek(1)
            and window.rfind(EOCD_SIGNATURE, max(len(window) - EOCD_SIZE - _U16_MAX, 0))
            >= 0
        ):
            self.source.unread(window)
            return
        raise CorruptionError(
            f"no ZIP local header at the start of the stream or within its first "
            f"{SFX_MAX} bytes"
        )

    def _scan_for_local_header(self) -> bytearray | None:
        """Move to the first local header the detector's validator accepts, and
        return ``None``; with none in the window, return the bytes read.

        A candidate counts only when its signature lies wholly inside the first
        :data:`SFX_MAX` bytes, as ``sfx.scan_for_magic`` requires; one near the end
        is judged on its whole header, so up to :data:`VALIDATOR_PEEK_MAX` more are
        read. This is not ``scan_for_magic`` itself because the walk needs every
        byte it read back, to put the ones after the header found in front of the
        stream, and ``scan_for_magic`` does not hand them back.
        Every byte read is kept, so the ones after the header found can be put back.
        Rejected candidates are not capped, as for
        the seekable ZIP read (``sfx.MAX_VALIDATED_CANDIDATES`` covers RAR and 7z):
        the window bounds the work, and the validator reads only the header.
        """
        window = bytearray()

        def peek_at(pos: int) -> Callable[[int], bytes]:
            def peek_more(n: int) -> bytes:
                while (
                    len(window) < pos + n and len(window) < SFX_MAX + VALIDATOR_PEEK_MAX
                ):
                    more = self.source.read(_READ_CHUNK)
                    if not more:
                        break
                    window.extend(more)
                return bytes(window[pos : pos + n])

            return peek_more

        # An executable's overlay start first, as detection and the RAR and 7z scans judge it:
        # a decoy header in the program's own sections never competes with the payload.
        layout = executable_layout(peek_at(0)(LAYOUT_PREFIX), None)
        if (
            layout is not None
            and layout.overlay_start + len(LOCAL_HEADER_SIGNATURE) <= SFX_MAX
        ):
            first = peek_at(layout.overlay_start)
            if (
                first(len(LOCAL_HEADER_SIGNATURE)) == LOCAL_HEADER_SIGNATURE
                and validate_zip_local_header(first, None) is HitOutcome.VALID
            ):
                self.source.unread(window[layout.overlay_start :])
                return None
        searched = 0
        while True:
            pos = window.find(LOCAL_HEADER_SIGNATURE, searched, SFX_MAX)
            if pos >= 0:
                if validate_zip_local_header(peek_at(pos), None) is HitOutcome.VALID:
                    self.source.unread(window[pos:])
                    return None
                searched = pos + 1
                continue
            searched = max(len(window) - len(LOCAL_HEADER_SIGNATURE) + 1, 0)
            if len(window) >= SFX_MAX:
                return window
            more = self.source.read(min(_READ_CHUNK, SFX_MAX - len(window)))
            if not more:
                return window
            window.extend(more)

    def _read_local_header(self) -> LocalEntry:
        """Consume the local header at the current position and return its entry.

        A header with bit 3 clear that defers a size to a ZIP64 extra field must hold
        it there, since nothing after the data would supply it.
        """
        offset = self.source.offset
        fixed = self.source.read(LOCAL_HEADER_SIZE)
        if len(fixed) != LOCAL_HEADER_SIZE:
            raise truncated_local_header()
        variable_len = local_header_variable_length(fixed)
        variable = self.source.read(variable_len)
        if len(variable) != variable_len:
            raise truncated_local_header()
        header = local_header_from(
            fixed, variable, self.source.offset, zip64_sizes=True
        )
        entry = LocalEntry(
            index=self._index,
            offset=offset,
            header=header,
            zip64=_has_zip64_extra(header.extra),
        )
        if not entry.deferred:
            # Whether a field supplied each size, not its value: a field can hold all
            # ones as a real size. With no other source of sizes, a deferral no field
            # holds is refused rather than read as a size of 4 GiB.
            compressed, uncompressed = local_zip64_sizes(
                header.extra, *local_stored_sizes(fixed)
            )
            if compressed is None or uncompressed is None:
                which = "compressed" if compressed is None else "uncompressed"
                raise CorruptionError(
                    f"ZIP local header #{self._index} defers its {which} size to "
                    "a ZIP64 extra field that does not hold it"
                )
        self._index += 1
        return entry

    def scan(self, entry: LocalEntry) -> DescriptorScan:
        """The data of the bit-3 member ``entry``, which :meth:`next_entry` returned
        last, read up to its descriptor."""
        header = entry.header
        encrypted = bool(header.flags & _ZIP_MASK_ENCRYPTED)
        check_crc = header.method == _METHOD_STORED and not encrypted
        return DescriptorScan(self.source, entry, check_crc=check_crc)

    def skip_member(self, entry: LocalEntry) -> DataDescriptor | None:
        """Move past the data and data descriptor of ``entry``, which
        :meth:`next_entry` returned last, without decoding them. Returns the data
        descriptor of a bit-3 member, ``None`` for any other."""
        if entry.deferred:
            return self.scan(entry).run()
        size = entry.header.compressed_size
        skipped = self.source.skip(size)
        if skipped < size:
            raise TruncatedError(
                f"ZIP stream ends inside member #{entry.index}'s data "
                f"({skipped} of {size} bytes)"
            )
        return None


def missing_end_record_error(
    read_at: ReadAt,
    members_end: int,
    after: str,
    stopped: int,
    *,
    file_size: int,
    origin: int = 0,
) -> ArchiveyError | None:
    """Why no end record follows the members, from the first four bytes after them
    (at stream offset ``members_end``, ``after`` the walk's last member) and those
    where the step over the directory stopped (``stopped``, ``step_over_directory``).

    ``origin`` is where ``read_at``'s offset 0 sits in the file: nonzero for the
    seekable reader's region behind a stub. The message names file offsets, as every
    message does.

    The stream ends inside the directory, a ZIP64 end record declares a size the
    stream does not hold, bytes that are no ZIP record follow the directory, the
    directory is encrypted, or no ZIP structure follows the members at all. ``None`` for
    bytes that start an end record: the end records' own fault, in the parser's words.
    """
    head = read_at(members_end, 4)
    if head == CENTRAL_HEADER_SIGNATURE:
        rest = read_at(stopped, 4)
        if rest == ZIP64_EOCD_SIGNATURE:
            header = read_at(stopped, 12)
            if len(header) == 12:
                declared = struct.unpack_from("<Q", header, 4)[0]
                # ``step_over_directory`` stops on this same bound. Twelve bytes were
                # read, so the stream holds at least those.
                room = file_size - stopped - 12
                assert room >= 0
                if declared > room:
                    return TruncatedError(
                        "ZIP64 end of central directory record at stream offset "
                        f"{origin + stopped} declares {declared} bytes after its first twelve, "
                        "and the stream ends inside that record"
                    )
        if len(rest) == 4 and rest not in _STEPPED_OVER:
            return CorruptionError(
                f"bytes at stream offset {origin + stopped} after the central "
                "directory are "
                "not a ZIP record, and no end of central directory record follows "
                "them"
            )
        return TruncatedError(
            "ZIP stream ends inside the central directory, before the end of "
            "central directory record"
        )
    if head == ARCHIVE_EXTRA_DATA_SIGNATURE:
        return UnsupportedFeatureError(STRONG_ENCRYPTED_DIRECTORY_MSG)
    if head not in _DIRECTORY_STARTS:
        return CorruptionError(
            f"bytes at stream offset {origin + members_end} {after} are not a ZIP "
            "header, and "
            "no end of central directory record follows them"
        )
    return None


def local_entry_at(
    read_at: ReadAt, index: int, offset: int, *, damaged_signature: bool = False
) -> LocalEntry:
    """The local entry at stream ``offset`` as the walk reads it, sizes from a ZIP64
    extra field included, for listing the members a walk found.
    ``damaged_signature`` is for one the walk followed over a damaged signature
    (``LocalEntry.damaged_signature``): its other fields are read as they are."""
    if damaged_signature:
        read_file = read_at

        def read_at(at: int, n: int) -> bytes:
            data = read_file(at, n)
            return LOCAL_HEADER_SIGNATURE + data[4:] if at == offset else data

    header = read_local_header(read_at, offset, zip64_sizes=True)
    return LocalEntry(
        index=index,
        offset=offset,
        header=header,
        zip64=_has_zip64_extra(header.extra),
        damaged_signature=damaged_signature,
    )


__all__ = [
    "DATA_DESCRIPTOR_SIGNATURE",
    "DataDescriptor",
    "DescriptorScan",
    "ForwardSource",
    "LocalEntry",
    "LocalHeaderWalk",
    "local_entry_at",
    "match_descriptor",
    "missing_end_record_error",
]
