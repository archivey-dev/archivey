"""LZO1X, and the ``.lzo`` file format ``lzop`` writes around it: the Python decoder,
the lzop header and the block framing, on public archivey names only.

LZO1X has no stream framing of its own: a block is decoded whole, to a size the
container stores (a SquashFS block, an lzop block). Three decoders can decode a block,
tried in this order: ``archivey-speedups`` (a Rust port of archivey's Python decoder)
when it is installed and allowed; ``compress-utils`` (its LZO1X decoder is derived
from lzokay) when it is installed and built with LZO1X, which is a build option
(``is_available``); and archivey's decoder in Python (:func:`lzo1x_decompress_python`).
``lzop_codec`` picks through public calls, for ``.lzo`` files and for raw LZO1X
(``lzo_codec``). The Python one follows ``lzo1x_decompress_safe`` in the Linux kernel
(``lib/lzo/lzo1x_decompress_safe.c``), without the LZO-RLE extension, which neither
lzop nor SquashFS writes.

Every read is checked: a run of literals or a match that would pass the end of the
input, write past the limit or copy from before the start of the output raises
:class:`LzoError`, and so do input left after the end marker and an end marker of a
length other than 3, which no writer produces. liblzo2, and so ``lzop``, accepts any
length there; the Linux kernel and all three decoders archivey uses refuse it.
compress-utils and the Python decoder agree on every block measured
(``dev-docs/investigations/lzo-compress-utils-vs-python-lzo.md``); archivey-speedups
gives the Python decoder's bytes and messages (``tests/test_kernels.py``).

The lzop format (``lzop`` 1.04, ``header.c`` and ``lzop.c``): a 9-byte magic, a header
with the method, flags, mode, mtime and stored name, closed by a checksum, then blocks.
Each block is its decoded length (0 ends the file), its stored length, the optional
checksums the flags ask for, then the data: stored as is when the two lengths are equal,
else LZO1X. A further file may follow, starting with the magic again.
"""

from __future__ import annotations

import re
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass, replace

from archivey.exceptions import CorruptionError, UnsupportedFeatureError
from archivey.formats import BlockStart


class LzoError(ValueError):
    """The data is not a valid LZO1X stream, or decodes to more than the limit."""


# Each zero extends a literal or match length by 255 bytes. Handling the first four
# inline avoids a regex call on short extensions. The C-level search skips longer
# runs without a Python step per byte. Nonzero extensions need no scan.
#
# Both sites deliberately unroll the four checks: a bounded loop measured slower
# on short extensions, and a helper adds a call. Keep the two copies in step.
# Runs of about five to eight zeros pay for both the inline prefix and the regex
# call, so they can be slightly slower than either scan alone.
_FIND_NONZERO = re.compile(rb"[^\x00]").search


def lzo1x_decompress_python(data: bytes, limit: int) -> bytes:
    """Decode the LZO1X block ``data`` (no header) to at most ``limit`` bytes."""
    out = bytearray()
    end = len(data)
    ip = 0
    # ``state`` is the number of literals the last instruction copied (0 to 3), or 4
    # after a longer literal run; it decides what an instruction byte below 16 means.
    state = 0
    if end and data[0] > 17:
        t = data[0] - 17
        ip = 1
        if ip + t > end:
            raise LzoError("a literal run passes the end of the input")
        if t > limit:
            raise LzoError(f"the data decodes to more than {limit} bytes")
        out += data[ip : ip + t]
        ip += t
        state = 4 if t > 3 else t
    while True:
        if ip >= end:
            raise LzoError("the input ends inside an instruction")
        t = data[ip]
        ip += 1
        if t < 16:
            if state == 0:
                # A literal run of 4 or more bytes.
                if t == 0:
                    zeros = ip
                    if ip < end and data[ip] == 0:
                        ip += 1
                        if ip < end and data[ip] == 0:
                            ip += 1
                            if ip < end and data[ip] == 0:
                                ip += 1
                                if ip < end and data[ip] == 0:
                                    ip += 1
                                    if ip < end and data[ip] == 0:
                                        found = _FIND_NONZERO(data, ip)
                                        ip = found.start() if found is not None else end
                    if ip >= end:
                        raise LzoError("the input ends inside an instruction")
                    t = (ip - zeros) * 255 + 15 + data[ip]
                    ip += 1
                count = t + 3
                if ip + count > end:
                    raise LzoError("a literal run passes the end of the input")
                if len(out) + count > limit:
                    raise LzoError(f"the data decodes to more than {limit} bytes")
                out += data[ip : ip + count]
                ip += count
                state = 4
                continue
            if ip >= end:
                raise LzoError("the input ends inside an instruction")
            if state != 4:
                # A 2-byte match close behind, after a short literal run.
                distance = 1 + (t >> 2) + (data[ip] << 2)
                length = 2
            else:
                # A 3-byte match from 2 to 3 KiB back, after a long literal run.
                distance = 0x801 + (t >> 2) + (data[ip] << 2)
                length = 3
            ip += 1
            nxt = t & 3
        elif t >= 64:
            if ip >= end:
                raise LzoError("the input ends inside an instruction")
            distance = 1 + ((t >> 2) & 7) + (data[ip] << 3)
            ip += 1
            length = (t >> 5) + 1
            nxt = t & 3
        else:
            if t >= 32:
                length = t & 31
                base = 31
            else:
                length = t & 7
                base = 7
            if length == 0:
                zeros = ip
                if ip < end and data[ip] == 0:
                    ip += 1
                    if ip < end and data[ip] == 0:
                        ip += 1
                        if ip < end and data[ip] == 0:
                            ip += 1
                            if ip < end and data[ip] == 0:
                                ip += 1
                                if ip < end and data[ip] == 0:
                                    found = _FIND_NONZERO(data, ip)
                                    ip = found.start() if found is not None else end
                if ip >= end:
                    raise LzoError("the input ends inside an instruction")
                length = (ip - zeros) * 255 + base + data[ip]
                ip += 1
            length += 2
            if ip + 2 > end:
                raise LzoError("the input ends inside an instruction")
            field = data[ip] | data[ip + 1] << 8
            ip += 2
            nxt = field & 3
            if t >= 32:
                distance = 1 + (field >> 2)
            else:
                distance = ((t & 8) << 11) + (field >> 2)
                if distance == 0:
                    # The end marker: every writer puts 17, 0, 0, a length of 3. The
                    # kernel's decoder, which reads SquashFS images, and compress-utils
                    # refuse any other length, and so does this; liblzo2 takes any.
                    # All of them ignore the low 2 bits.
                    if length != 3:
                        raise LzoError(
                            f"the end marker has a length of {length}, not 3"
                        )
                    if ip != end:
                        raise LzoError(f"{end - ip} bytes follow the end marker")
                    return bytes(out)
                distance += 0x4000
        start = len(out) - distance
        if start < 0:
            raise LzoError("a match refers to bytes before the start of the output")
        if len(out) + length > limit:
            raise LzoError(f"the data decodes to more than {limit} bytes")
        if distance >= length:
            out += out[start : start + length]
        else:
            # The match overlaps what it writes: it repeats its last ``distance`` bytes.
            pattern = bytes(out[start:])
            whole, rest = divmod(length, distance)
            out += pattern * whole + pattern[:rest]
        if nxt:
            if ip + nxt > end:
                raise LzoError("a literal run passes the end of the input")
            if len(out) + nxt > limit:
                raise LzoError(f"the data decodes to more than {limit} bytes")
            out += data[ip : ip + nxt]
            ip += nxt
        state = nxt


# --- lzop ------------------------------------------------------------------------------

LZOP_MAGIC = b"\x89LZO\x00\r\n\x1a\n"

_F_ADLER32_D = 0x1
_F_ADLER32_C = 0x2
_F_H_EXTRA_FIELD = 0x40
_F_CRC32_D = 0x100
_F_CRC32_C = 0x200
_F_H_FILTER = 0x800
_F_H_CRC32 = 0x1000
# lzop's F_MASK, F_OS_MASK and F_CS_MASK: any other bit is one lzop refuses.
_F_KNOWN = 0x3FFF | 0xFF000000 | 0x00F00000
# M_LZO1X_1, M_LZO1X_1_15 and M_LZO1X_999 all write LZO1X.
_LZO1X_METHODS = frozenset({1, 2, 3})
# lzop's MAX_BLOCK_SIZE: it writes 256 KiB blocks (BLOCK_SIZE) and reads up to 64 MiB.
# A block is decoded whole, so a block's declared size is what it allocates: above
# 64 MiB lzop itself refuses the file, and archivey does too (CorruptionError). Below
# it, the codec checks the size against the caller's limits (``_block_check`` in
# ``lzop_codec``, which ``LzopHandler.decompressor`` passes to ``LzopDecompressor``).
LZOP_BLOCK_SIZE = 256 * 1024
_MAX_BLOCK = 64 * 1024 * 1024

_U16 = struct.Struct(">H")
_U32 = struct.Struct(">I")


@dataclass(frozen=True, slots=True, kw_only=True)
class LzopHeader:
    """The fields of an lzop file header that archivey uses. A seek point at a block
    carries its file's flags, which say what checksums each block has."""

    flags: int
    method: int
    mode: int
    mtime: int
    name: bytes
    # The header's length from the magic through its checksum, and its extra field when
    # that is read.
    length: int


def parse_lzop_header(
    buf: bytes | bytearray, check_size: Callable[[int], None] | None = None
) -> LzopHeader | None:
    """The header at the start of ``buf``, or ``None`` when ``buf`` ends inside it.

    Raises :class:`CorruptionError` for a damaged header and
    :class:`UnsupportedFeatureError` for a method or filter archivey does not decode.
    ``check_size`` is given an extra field's declared length before the field is
    waited for, as a block's decoded size is, and raises to refuse it.
    """
    header = parse_lzop_fields(buf)
    if header is None or not header.flags & _F_H_EXTRA_FIELD:
        return header
    start = header.length
    if len(buf) < start + 4:
        return None
    extra_len = _U32.unpack_from(buf, start)[0]
    if extra_len > _MAX_BLOCK:
        raise CorruptionError("lzop header extra field is too long")
    if check_size is not None:
        check_size(extra_len)
    end = start + 4 + extra_len
    if len(buf) < end + 4:
        return None
    # As lzop's read_header: the checksum covers the length and the field.
    covered = bytes(buf[start:end])
    expected = _U32.unpack_from(buf, end)[0]
    actual = zlib.crc32(covered) if header.flags & _F_H_CRC32 else zlib.adler32(covered)
    if actual != expected:
        raise CorruptionError("lzop header extra field checksum mismatch")
    return replace(header, length=end + 4)


def parse_lzop_fields(buf: bytes | bytearray) -> LzopHeader | None:
    """:func:`parse_lzop_header` without the extra field, which has a checksum of its
    own: every field of the result is checked, and ``length`` is where the extra field
    starts when ``flags`` says there is one."""
    if len(buf) < len(LZOP_MAGIC):
        return None
    if buf[: len(LZOP_MAGIC)] != LZOP_MAGIC:
        raise CorruptionError("not an lzop file: bad magic")
    pos = len(LZOP_MAGIC)
    start = pos

    def take(n: int) -> bytes | None:
        nonlocal pos
        if pos + n > len(buf):
            return None
        piece = bytes(buf[pos : pos + n])
        pos += n
        return piece

    fixed = take(4)
    if fixed is None:
        return None
    version = _U16.unpack_from(fixed, 0)[0]
    if version < 0x0900:
        raise CorruptionError(
            f"lzop header version {version:#x} is not one lzop writes"
        )
    new = version >= 0x0940
    if new:
        needed_raw = take(2)
        if needed_raw is None:
            return None
        needed = _U16.unpack(needed_raw)[0]
        if needed > 0x1040:
            raise UnsupportedFeatureError(
                f"this lzop file needs lzop {needed:#x} or later to extract"
            )
    method_level = take(2 if new else 1)
    if method_level is None:
        return None
    method = method_level[0]
    flags_raw = take(4)
    if flags_raw is None:
        return None
    flags = _U32.unpack(flags_raw)[0]
    if flags & ~_F_KNOWN & 0xFFFFFFFF:
        raise CorruptionError(f"lzop header has unknown flags {flags:#x}")
    if flags & _F_H_FILTER:
        filt = take(4)
        if filt is None:
            return None
        if _U32.unpack(filt)[0] != 0:
            raise UnsupportedFeatureError(
                "lzop files written with a filter are not supported"
            )
    # The mode, the low 32 bits of the mtime, and from 0x0940 the high 32 bits.
    times = take(12 if new else 8)
    if times is None:
        return None
    mode = _U32.unpack_from(times, 0)[0]
    mtime = _U32.unpack_from(times, 4)[0]
    if new:
        mtime |= _U32.unpack_from(times, 8)[0] << 32
    name_len_raw = take(1)
    if name_len_raw is None:
        return None
    name = take(name_len_raw[0])
    if name is None:
        return None
    checksum_raw = take(4)
    if checksum_raw is None:
        return None
    covered = bytes(buf[start : pos - 4])
    expected = _U32.unpack(checksum_raw)[0]
    actual = zlib.crc32(covered) if flags & _F_H_CRC32 else zlib.adler32(covered)
    if actual != expected:
        raise CorruptionError("lzop header checksum mismatch")
    if method not in _LZO1X_METHODS:
        raise UnsupportedFeatureError(
            f"lzop method {method} is not supported (only the LZO1X methods 1 to 3)"
        )
    return LzopHeader(
        flags=flags, method=method, mode=mode, mtime=mtime, name=name, length=pos
    )


class LzopDecompressor:
    """One lzop file, with the ``bz2.BZ2Decompressor`` interface (``FramedDecoder``).

    Holds at most one block of input and its output, each at most 64 MiB, the most
    lzop reads. ``check_block`` is given each block's declared decoded size, and the
    header's extra field length, before anything is allocated for it, and raises to
    refuse it.
    """

    # A block that fails (damage, a refused size, a decoder child that died) raises
    # only once the blocks before it are handed out (``_raise_after``), which the
    # codec declares (``holds_back_errors``).

    def __init__(
        self,
        decode_block: Callable[[bytes, int], bytes],
        check_block: Callable[[int], None] | None = None,
        *,
        restart: BlockStart | None = None,
    ) -> None:
        self._decode_block = decode_block
        self._check_block = check_block
        self._in = bytearray()
        self._out = bytearray()
        # A block that fails its decode or check while a good block's output is still
        # held: that output is handed out first, and this raises once it is gone
        # (``dev-docs/topics/member-streams.md`` §2).
        self._raise_after: Exception | None = None
        self._header: LzopHeader | None = None
        self._ended = False
        self.unused_data = b""
        # Input bytes parsed and output bytes decoded since this decompressor started,
        # and the blocks begun since :meth:`block_starts` last asked.
        self._consumed = 0
        self._decoded = 0
        self._block_starts: list[BlockStart] = []
        if restart is not None:
            self._restart_at(restart.state)

    def block_starts(self) -> list[BlockStart]:
        """The blocks decoded and checked since the last call: their input and output
        offsets from this decompressor's start, and the file's header flags, which is what
        :meth:`_restart_at` needs. lzop compresses every block on its own, and its
        checksums cover one block, so a decode can start at any block."""
        starts, self._block_starts = self._block_starts, []
        return starts

    def _restart_at(self, state: object) -> None:
        """Start inside a file whose header's flags are ``state``: the input begins
        at a block header."""
        assert isinstance(state, int)
        assert self._header is None and not self._in
        # Only the flags matter past the header: which checksums each block has.
        self._header = LzopHeader(
            flags=state, method=0, mode=0, mtime=0, name=b"", length=0
        )

    @property
    def eof(self) -> bool:
        return self._ended and not self._out

    @property
    def needs_input(self) -> bool:
        # False after a failed block, so the next call is made at once and raises.
        return self._raise_after is None and not self._out and not self._ended

    def decompress(self, data: bytes, max_length: int = -1) -> bytes:
        if self._raise_after is not None:
            raise self._raise_after
        if self._ended:
            if data:
                self.unused_data += data
        else:
            self._in += data
        self._fill()
        n = len(self._out) if max_length < 0 else min(max_length, len(self._out))
        out = bytes(self._out[:n])
        del self._out[:n]
        # With the output used up, decode the next block the input holds, so
        # ``needs_input`` is true only when no whole block is left unread.
        try:
            self._fill()
        except Exception as exc:
            # Any error, not only damage: a decoder child that died before this
            # block raises ``ResourceUnavailableError``, and the output in hand is
            # still good.
            if not out:
                raise
            self._raise_after = exc
        return out

    def _fill(self) -> None:
        """Decode a block only when the output held is used up, so ``max_length``
        bounds what is held to about one block."""
        while not self._out and not self._ended and self._step():
            pass

    def _step(self) -> bool:
        """Parse the header or one block from the input held; False when more input
        is needed first."""
        buf = self._in
        if self._header is None:
            header = parse_lzop_header(buf, self._check_block)
            if header is None:
                return False
            self._header = header
            del buf[: header.length]
            self._consumed += header.length
            return True
        flags = self._header.flags
        if len(buf) < 4:
            return False
        dst_len = _U32.unpack_from(buf, 0)[0]
        if dst_len == 0:
            self._ended = True
            self.unused_data = bytes(buf[4:])
            buf.clear()
            return False
        if dst_len > _MAX_BLOCK:
            raise CorruptionError(
                f"lzop block of {dst_len} bytes is over the 64 MiB lzop reads"
            )
        if self._check_block is not None:
            self._check_block(dst_len)
        if len(buf) < 8:
            return False
        src_len = _U32.unpack_from(buf, 4)[0]
        if src_len > dst_len or src_len == 0:
            raise CorruptionError(
                f"lzop block stores {src_len} bytes for {dst_len} decoded bytes"
            )
        pos = 8
        d_adler = d_crc = c_adler = c_crc = None
        if flags & _F_ADLER32_D:
            d_adler, pos = pos, pos + 4
        if flags & _F_CRC32_D:
            d_crc, pos = pos, pos + 4
        if src_len < dst_len:
            if flags & _F_ADLER32_C:
                c_adler, pos = pos, pos + 4
            if flags & _F_CRC32_C:
                c_crc, pos = pos, pos + 4
        if len(buf) < pos + src_len:
            return False
        raw = bytes(buf[pos : pos + src_len])

        def check(at: int | None, value: int, what: str) -> None:
            if at is not None and _U32.unpack_from(buf, at)[0] != value:
                raise CorruptionError(f"lzop block {what} checksum mismatch")

        check(c_adler, zlib.adler32(raw), "compressed data")
        check(c_crc, zlib.crc32(raw), "compressed data")
        if src_len == dst_len:
            block = raw
        else:
            try:
                block = self._decode_block(raw, dst_len)
            except LzoError as exc:
                raise CorruptionError(f"lzop block: {exc}") from None
            if len(block) != dst_len:
                raise CorruptionError(
                    f"lzop block decodes to {len(block)} bytes, not the {dst_len} stored"
                )
        check(d_adler, zlib.adler32(block), "data")
        check(d_crc, zlib.crc32(block), "data")
        del buf[: pos + src_len]
        self._out += block
        self._block_starts.append(
            BlockStart(self._consumed, self._decoded, self._header.flags)
        )
        self._consumed += pos + src_len
        self._decoded += dst_len
        return True
