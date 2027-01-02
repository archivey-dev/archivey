"""LHA's static-Huffman LZ77 methods (``-lh4-`` to ``-lh7-``, ``-lhx-``, ``-lk7-``),
and ARJ's methods 1 to 3, which are the same format, decoded in Python.

LHA 2 replaced LHarc's ``-lh1-`` with these methods, and later tools added larger
windows. They share one bit stream layout: blocks of up to 65 535 commands, each block
opening with three Huffman code tables. A command is a literal byte, or a match of 3 to
256 bytes at a distance whose bit count is Huffman-coded and whose low bits follow. The
bit stream is read most significant bit first. A member is one stream, decoded on its
own: LHA is not solid.

The decoder follows lhasa's ``lh_new_decoder.c`` (the tool Debian ships as ``lha``),
and so agrees with it on every LHA stream lhasa reads:

- the window starts filled with spaces, so a match that reaches back before the first
  byte of output copies spaces;
- ``-lh4-`` decodes with ``-lh5-``'s tables and window: LHA wrote it with a smaller
  dictionary, which only lowers the largest distance;
- ``-lk7-`` is LHARK's own ``-lh7-`` (lhasa's name for it), with longer matches and
  another distance coding, after Jason Summers' notes on LHARK;
- a table with a zero count is a single symbol coded with no bits;
- a count over the table's size is cut to its size, as lhasa does;
- decoding stops at the member's size, and input left after it is ignored;
- ARJ methods 1 to 3 (the ``"arj"`` entry) are ``-lh6-``'s layout with ARJ's 26 624-byte
  dictionary. A match before the first byte of output copies the window's spaces there
  too: ARJ's own decoder reads an uninitialised buffer instead, ARJ writers never make
  such a match, and the member's CRC-32 refuses the result. That is archivey's choice;
  ``arj_fast_decoder`` (method 4) refuses the same match as ``CorruptionError``.

Where lhasa decodes damage into bytes the CRC then refuses, this decoder raises
``CorruptionError`` at once: a code length over 16 bits, a table that overfills or
underfills its code space, or a match distance past the window.

Zoo's LZH (method 2) is ``-lh5-`` and is decoded here too. :class:`LzhStream` is the
member stream LHA and Zoo share. It runs over archivey-speedups' ``lzh`` kernel, or
over :func:`decompressor` without it.
"""

from __future__ import annotations

import typing
from collections import deque
from collections.abc import Callable
from itertools import compress
from typing import TYPE_CHECKING, BinaryIO, NamedTuple, Protocol

from archivey.exceptions import ArchiveyUsageError, CorruptionError, TruncatedError
from archivey.formats import ReadStream

if TYPE_CHECKING:
    from archivey.speedups import LzhFactory

# ``typing.override`` (Python 3.12) where there is one. A format written outside
# archivey carries the same lines, so the module imports no internal name for it.
if TYPE_CHECKING:
    from typing_extensions import override
else:
    override = getattr(typing, "override", lambda method: method)

# ── Huffman tables ───────────────────────────────────────────────────────────────────
#
# Two-level decoding tables for canonical Huffman codes read most significant bit
# first. CAB's LZX decoder builds its tables the same way
# (``huffman_table`` in the package archivey-package-formats); LZH keeps its own copy,
# since LHA and ARJ leave core in another package than CAB. The copy is kept identical
# to that module, so it has two paths LZH never takes: a length over ``MAX_CODE`` (LZH
# refuses one before it builds a table) and ``may_be_empty=False``.
#
# A code assigns its codes in order of length, then of symbol, starting from all zeros,
# so the shortest codes come first. Every code is at most 16 bits. Each table is a root
# indexed by the next ``min(longest code, 10)`` bits and, under each root entry whose
# codes are longer, a sub-table as wide as the longest of them. A stream may rebuild its
# tables often (an LHA block can be nearly empty), so the cost of a build follows the
# code it decodes, not the 65 536 entries a one-level 16-bit table would fill.

MAX_CODE = 16
ROOT_BITS = 10

Tree = tuple[list[int], int]
"""A decoding table and its root width in bits.

A root entry ``symbol << 5 | length`` decodes a code of ``length`` bits. A negative
root entry ``~(start << 5 | bits)`` points to a sub-table at ``start``, indexed by the
``bits`` bits after the root's; its entries hold the length past the root.
"""


def build_table(
    lengths: list[int], count: int, what: str, *, may_be_empty: bool = True
) -> Tree | None:
    """The two-level decoding table for the canonical code of ``lengths[:count]``.

    A length above ``MAX_CODE`` (an LZX delta that wrapped below 0) gives its symbol no
    code. ``None`` for a tree whose lengths are all 0 when ``may_be_empty``; a code
    that overfills or underfills the code space is damage, and so is any other empty
    tree.
    """
    by_length: list[list[int]] = [[] for _ in range(MAX_CODE + 1)]
    nonzero = False
    for symbol in compress(range(count), lengths[:count]):
        nonzero = True
        if lengths[symbol] <= MAX_CODE:
            by_length[lengths[symbol]].append(symbol)
    if not nonzero:
        if may_be_empty:
            return None
        raise CorruptionError(f"{what} tree has no codes")
    longest = max((n for n in range(1, MAX_CODE + 1) if by_length[n]), default=0)
    if not longest:
        raise CorruptionError(f"{what} tree does not fill its code space")
    root = min(longest, ROOT_BITS)
    # ``pos`` is where the next code starts, in units of 2**-16 of the code space.
    full = 1 << MAX_CODE
    shift = MAX_CODE - root
    pos = 0
    table = [0] * (1 << root)
    # Codes past the root, in code order: (start, length, symbol).
    long_codes: list[tuple[int, int, int]] = []
    for length in range(1, longest + 1):
        span = 1 << (MAX_CODE - length)
        symbols = by_length[length]
        if pos + span * len(symbols) > full:
            raise CorruptionError(f"{what} tree overfills its code space")
        if length <= root:
            fill = 1 << (root - length)
            for symbol in symbols:
                at = pos >> shift
                table[at : at + fill] = [symbol << 5 | length] * fill
                pos += span
        else:
            for symbol in symbols:
                long_codes.append((pos, length, symbol))
                pos += span
    if pos != full:
        raise CorruptionError(f"{what} tree does not fill its code space")
    # Codes come in length order, so those under one root entry are consecutive and
    # the last is the longest: the sub-table is as wide as it needs.
    low = (1 << shift) - 1
    i = 0
    while i < len(long_codes):
        prefix = long_codes[i][0] >> shift
        j = i
        while j + 1 < len(long_codes) and long_codes[j + 1][0] >> shift == prefix:
            j += 1
        bits = long_codes[j][1] - root
        start = len(table)
        table += [0] * (1 << bits)
        table[prefix] = ~(start << 5 | bits)
        for code_pos, length, symbol in long_codes[i : j + 1]:
            at = start + ((code_pos & low) >> (shift - bits))
            fill = 1 << (root + bits - length)
            table[at : at + fill] = [symbol << 5 | (length - root)] * fill
        i = j + 1
    return table, root


class LzhMethod(NamedTuple):
    window_bits: int
    """The window is ``2**window_bits`` bytes."""
    offset_bits: int
    """Width of the offset table's count field: the table has up to
    ``2**offset_bits - 1`` codes."""
    codes: int
    """Symbols in the command table: 256 literals, then match lengths."""
    lhark: bool = False


METHODS: dict[str, LzhMethod] = {
    "-lh4-": LzhMethod(14, 4, 510),
    "-lh5-": LzhMethod(14, 4, 510),
    "-lh6-": LzhMethod(16, 5, 510),
    "-lh7-": LzhMethod(17, 5, 510),
    # UNLHA32's extension: a 512 KiB dictionary, which lhasa decodes in a 1 MiB ring.
    "-lhx-": LzhMethod(20, 5, 510),
    "-lk7-": LzhMethod(16, 6, 289, lhark=True),
    # ARJ methods 1 to 3: the same stream, from the same ar002 code, with a 26 624-byte
    # dictionary (unarj's DDICSIZ) and offset codes up to 16 (NP 17, PBIT 5).
    "arj": LzhMethod(15, 5, 510),
}

_TEMP_COUNT_BITS = 5
_TEMP_MAX = (1 << _TEMP_COUNT_BITS) - 1
_COMMAND_COUNT_BITS = 9
_THRESHOLD = 3
# Output is handed over in pieces of about this size; the window stays behind them.
_CHUNK = 1 << 16
# Bits made available before each command, enough for the longest one (68 bits).
COMMAND_BITS = 72
# Bits a block header may read, with a command's look-ahead: 16 for the command count,
# 5 + 31 * 13 + 2 for the code-length table, 9 + 510 * 25 for the command table, and
# 6 + 63 * 13 for the offset table come to 14 010 bits. Before flush() a block header
# starts only with this much input at hand, so it never runs out inside one.
HEADER_BITS = 2048 * 8
# Zero bytes read past the end of the input at a time.
_ZEROS = bytes(32)
_UNLIMITED = 1 << 62
# An unused table entry: decoding it is damage.
_NO_SYMBOL = 0xFFFF

_EMPTY: Tree = ([_NO_SYMBOL << 5], 0)


def _single(symbol: int) -> Tree:
    """A table of one symbol coded with no bits."""
    return [symbol << 5], 0


def is_zeros(data: bytes) -> bool:
    return data.count(0) == len(data)


class LhaPushDecoder:
    """The push interface, input and output that the decoders of every LHA and ARJ
    method, and of Zoo's LZW, share: ``lzma.LZMADecompressor``'s interface plus
    ``flush()``, the Python twin of ``archivey_speedups.lzh.Decompressor``, which
    decodes the same bytes with the same errors from the same calls.

    :meth:`decompress` queues its input and decodes as far as the input surely goes:
    a step (a command, or an LZH block header) starts only with :meth:`_need` bits of
    input at hand, so it never runs out inside one. :meth:`flush` marks the end of the
    input; past it the stream reads as zero bytes, and a decode that used them raises
    ``TruncatedError`` at the next step or at the end of the call. Decoding stops at
    ``size`` bytes, and input after them is ignored. ``max_length`` bounds what one
    call returns and how far it decodes (the last command may decode a little
    further, and the next call returns that first). A decode error raises from the
    call that finds it and from every later call.

    The output buffer starts with ``prefill`` spaces, the window as it stands before
    the first byte, and keeps ``history`` bytes behind the output it hands over.
    Input bits are read most significant first. Subclasses decode in
    :meth:`_decode`.
    """

    def __init__(
        self, method: str, size: int, *, history: int = 0, prefill: int = 0
    ) -> None:
        if size < 0:
            raise ValueError("a member size below 0")
        self._method = method
        self._left = size  # output bytes not yet decoded
        self._overran = False  # the last command went past ``size``
        # The window as it stands before the first byte, then output not yet handed
        # over from ``_start``. Repeating a one-byte bytearray fills it in place: a
        # listing builds a decoder for each MacLHA member, and -lhx-'s window is
        # 1 MiB.
        self._history = history
        self._out = bytearray(b" ") * prefill
        self._start = prefill
        # Input: queued runs, the run being read from ``_pos``, and a bit buffer of
        # ``_nbits`` bits. ``_loaded`` counts the bits moved into the bit buffer
        # (zero padding included), ``_given`` the bits of input given.
        self._queue: deque[bytes] = deque()
        self._buf = b""
        self._pos = 0
        self._bits = 0
        self._nbits = 0
        self._loaded = 0
        self._given = 0
        self._ended = False
        self._error: CorruptionError | ArchiveyUsageError | None = None

    # ── The decompressor interface ───────────────────────────────────────────────────

    def decompress(
        self, data: bytes | bytearray | memoryview, max_length: int = -1
    ) -> bytes:
        if self._error is not None:
            raise self._error
        if self._ended:
            raise ValueError("decompress() after flush()")
        if self.eof:
            raise EOFError("End of stream already reached")
        # The buffer's bytes, as the kernel reads them: never ``__bytes__`` or a
        # view's items.
        run = data if type(data) is bytes else memoryview(data).tobytes()
        if run:
            self._queue.append(run)
            self._given += 8 * len(run)
        return self._output(max_length)

    def flush(self, max_length: int = -1) -> bytes:
        """Mark the end of the input, and return the rest of the output, at most
        ``max_length`` bytes a call."""
        if self._error is not None:
            raise self._error
        self._ended = True
        return self._output(max_length)

    def close(self) -> None:
        """Nothing to give back: the twin runs in this process."""

    @property
    def eof(self) -> bool:
        """All the member's bytes are decoded and returned."""
        return self._done() and len(self._out) == self._start

    @property
    def needs_input(self) -> bool:
        """No output waits, and the input at hand does not reach through the next
        step."""
        if self._error is not None or self._ended or self._done():
            return False
        if len(self._out) != self._start:
            return False
        return self._given - self._loaded + self._nbits < self._need()

    @property
    def ends_clean(self) -> bool:
        """At :attr:`eof`, whether the last command ended with the member and nothing but
        zero bits is left of the input given: for a caller whose format allows nothing
        else at the member's end. ``False`` before it."""
        rest = self._bits & ((1 << self._nbits) - 1)
        return (
            self.eof
            and not self._overran
            and not rest
            and is_zeros(self._buf[self._pos :])
            and all(map(is_zeros, self._queue))
        )

    def _done(self) -> bool:
        """Every byte of the member is decoded."""
        return self._left == 0

    def _need(self) -> int:
        """Bits of input the next step starts only with, before :meth:`flush`."""
        raise NotImplementedError

    def _decode(self, want: int) -> None:
        """Decode until ``want`` bytes wait from ``_start``, the member ends, or the
        input given before :meth:`flush` may not reach through the next step; end
        with :meth:`_finish`."""
        raise NotImplementedError

    def _output(self, max_length: int) -> bytes:
        want = max_length if max_length >= 0 else _UNLIMITED
        out = self._out
        try:
            if len(out) - self._start < want and not self._done():
                self._decode(want)
        except (CorruptionError, TruncatedError) as exc:
            self._error = exc
            raise
        except BaseException:
            # Another exception (a KeyboardInterrupt, a signal handler's) stopped the
            # decode with its state half written back: later calls refuse.
            self._error = ArchiveyUsageError(
                f"the {self._method} decoder was interrupted inside a call and cannot"
                " go on"
            )
            raise
        data = bytes(out[self._start : self._start + want])
        self._start += len(data)
        # Drop handed-over output beyond the history.
        if self._start > self._history + 4 * _CHUNK:
            cut = self._start - self._history
            del out[:cut]
            self._start -= cut
        return data

    # ── Input ────────────────────────────────────────────────────────────────────────

    def _truncated(self) -> TruncatedError:
        return TruncatedError(
            f"the {self._method} stream ends before the member's data"
        )

    def _refill(self, need: int = 24) -> None:
        """Make at least ``need`` bits available from the input, or as many as the
        input given has before :meth:`flush`. Past the end of the input come zero
        bytes; :meth:`_check_overread` refuses output that needed them."""
        buf, pos = self._buf, self._pos
        bits, nbits = self._bits, self._nbits
        loaded = self._loaded
        while nbits < need:
            if pos >= len(buf):
                if self._queue:
                    buf, pos = self._queue.popleft(), 0
                    continue
                if not self._ended:
                    break
                buf, pos = _ZEROS, 0
            take = min(len(buf) - pos, 32)
            bits = (bits << (8 * take)) | int.from_bytes(buf[pos : pos + take], "big")
            nbits += 8 * take
            loaded += 8 * take
            pos += take
        self._buf, self._pos = buf, pos
        self._bits, self._nbits = bits & ((1 << nbits) - 1), nbits
        self._loaded = loaded

    def _check_overread(self) -> None:
        """Refuse output that needed the zero bytes past the input."""
        if self._loaded - self._nbits > self._given:
            raise self._truncated()

    def _ready(self, nbits: int, need: int) -> int:
        """Get ready for a step that reads at most ``need`` bits, once the bit buffer
        holds fewer than the floor this returned last (``nbits`` bits now; the caller
        stores its bit buffer first).

        Before :meth:`flush`: -1 when the input given may not reach through the step.
        After it: ``TruncatedError`` when the step starts past the input. Otherwise
        refill to ``need`` bits and return the new floor: ``need``, plus the zero
        bits the buffer holds past the input, so that a step starting above the
        floor surely starts inside the input and has ``need`` bits at hand."""
        if self._ended:
            if self._loaded - nbits > self._given:
                raise self._truncated()
        elif self._given - self._loaded + nbits < need:
            return -1
        self._refill(need)
        return need + max(0, self._loaded - self._given)

    def _finish(self) -> None:
        """Cut what the last command wrote past the member's end, then refuse output
        that needed the zero bytes past the input."""
        if self._left < 0:
            del self._out[len(self._out) + self._left :]
            self._left = 0
            self._overran = True
        self._check_overread()


class LzhDecoder(LhaPushDecoder):
    """Decodes one ``-lh4-`` to ``-lh7-``, ``-lhx-`` or ``-lk7-`` member, or an ARJ
    method 1 to 3 member (``"arj"``), of ``size`` bytes, with the push interface of
    :class:`LhaPushDecoder`: a block header starts only with :data:`HEADER_BITS` bits
    at hand, and a command only with :data:`COMMAND_BITS`."""

    def __init__(self, method: str, size: int) -> None:
        params = METHODS.get(method)
        if params is None:
            raise ValueError("no LZH method has that name")
        ring = 1 << params.window_bits
        super().__init__(method, size, history=ring, prefill=ring)
        self._params = params
        self._ring = ring
        self._block_left = 0
        self._commands: Tree = _EMPTY
        self._offsets: Tree = _EMPTY

    @property
    @override
    def ends_clean(self) -> bool:
        # A block that goes on past the member's size is leftover input too, even when
        # its commands take no bits.
        return self._block_left == 0 and super().ends_clean

    @override
    def _need(self) -> int:
        return HEADER_BITS if self._block_left == 0 else COMMAND_BITS

    def _read(self, n: int) -> int:
        if n == 0:
            return 0
        if self._nbits < n:
            self._refill()
            if self._nbits < n:  # only for n over 24
                high = self._read(n - 16)
                return high << 16 | self._read(16)
        self._nbits -= n
        return (self._bits >> self._nbits) & ((1 << n) - 1)

    def _symbol(self, tree: Tree, limit: int, what: str) -> int:
        table, root = tree
        if root == 0:
            symbol = table[0] >> 5
        else:
            if self._nbits < MAX_CODE:
                self._refill()
            bits, nbits = self._bits, self._nbits
            entry = table[(bits >> (nbits - root)) & ((1 << root) - 1)]
            if entry < 0:
                nbits -= root
                entry = ~entry
                sub = entry & 31
                entry = table[
                    (entry >> 5) + ((bits >> (nbits - sub)) & ((1 << sub) - 1))
                ]
            self._nbits = nbits - (entry & 31)
            symbol = entry >> 5
        if symbol >= limit:
            raise CorruptionError(f"{self._method} {what} table has no such code")
        return symbol

    # ── Block headers ────────────────────────────────────────────────────────────────

    def _length(self) -> int:
        """A code length: three bits, and past 7 one more for each 1 bit."""
        n = self._read(3)
        if n == 7:
            while self._read(1):
                n += 1
                if n > MAX_CODE:
                    raise CorruptionError(
                        f"{self._method} code length is over {MAX_CODE} bits"
                    )
        return n

    def _table(self, lengths: list[int], count: int, what: str) -> Tree:
        table = build_table(lengths, count, f"{self._method} {what}")
        return _EMPTY if table is None else table

    def _start_block(self) -> None:
        read = self._read
        self._block_left = read(16)
        # The table that codes the command table's code lengths.
        n = read(_TEMP_COUNT_BITS)
        if n == 0:
            temp = _single(read(_TEMP_COUNT_BITS))
        else:
            n = min(n, _TEMP_MAX)
            lengths = [0] * (_TEMP_MAX + 3)
            i = 0
            while i < n:
                lengths[i] = self._length()
                if i == 2:  # a 2-bit count of zero lengths follows the third
                    i += read(2)
                i += 1
            temp = self._table(lengths, min(n, _TEMP_MAX), "code length")
        codes = self._params.codes
        n = read(_COMMAND_COUNT_BITS)
        if n == 0:
            self._commands = _single(read(_COMMAND_COUNT_BITS))
        else:
            n = min(n, codes)
            lengths = [0] * codes
            i = 0
            while i < n:
                code = self._symbol(temp, _TEMP_MAX, "code length")
                if code - 2 > MAX_CODE:
                    raise CorruptionError(
                        f"{self._method} code length is over {MAX_CODE} bits"
                    )
                if code == 0:
                    i += 1
                elif code == 1:
                    i += read(4) + 3
                elif code == 2:
                    i += read(9) + 20
                else:
                    lengths[i] = code - 2
                    i += 1
            self._commands = self._table(lengths, n, "command")
        offset_bits = self._params.offset_bits
        n = read(offset_bits)
        if n == 0:
            self._offsets = _single(read(offset_bits))
        else:
            n = min(n, (1 << offset_bits) - 1)
            lengths = [self._length() for _ in range(n)]
            self._offsets = self._table(lengths, n, "offset")

    # ── Commands ─────────────────────────────────────────────────────────────────────

    @override
    def _decode(self, want: int) -> None:
        """Decode until ``want`` bytes wait from ``_start``, the member ends, or the
        input given before :meth:`flush` may not reach through the next block header
        or command."""
        out = self._out
        ring = self._ring
        codes = self._params.codes
        lhark = self._params.lhark
        limit = 1 << self._params.offset_bits
        target = self._start + want
        while len(out) < target and self._left > 0:
            if self._block_left == 0:
                if (
                    not self._ended
                    and self._given - self._loaded + self._nbits < HEADER_BITS
                ):
                    break
                self._start_block()
                self._check_overread()
                continue
            # The hot loop: the bit buffer and both tables in locals, each command
            # read with no call unless the buffer runs low.
            c_table, c_root = self._commands
            p_table, p_root = self._offsets
            c_mask = (1 << c_root) - 1
            p_mask = (1 << p_root) - 1
            budget = min(self._left, target - len(out))
            before = len(out)
            stop = before + budget
            left = self._block_left
            bits, nbits = self._bits, self._nbits
            # Below ``floor`` bits a command first checks its input: whether the
            # input given reaches through it (before flush()), or whether the
            # decode has used the zero bytes past the end (after it, when the bit
            # buffer holds some: ``floor`` then counts them).
            floor = COMMAND_BITS + max(0, self._loaded - self._given)
            stalled = False
            while left and len(out) < stop:
                if nbits < floor:
                    self._bits, self._nbits = bits, nbits
                    floor = self._ready(nbits, COMMAND_BITS)
                    if floor < 0:
                        stalled = True
                        break
                    bits, nbits = self._bits, self._nbits
                left -= 1
                if c_root:
                    entry = c_table[(bits >> (nbits - c_root)) & c_mask]
                    if entry < 0:
                        nbits -= c_root
                        entry = ~entry
                        sub = entry & 31
                        entry = c_table[
                            (entry >> 5) + ((bits >> (nbits - sub)) & ((1 << sub) - 1))
                        ]
                    nbits -= entry & 31
                    code = entry >> 5
                else:
                    code = c_table[0] >> 5
                if code < 256:
                    out.append(code)
                    continue
                if code >= codes:
                    raise CorruptionError(
                        f"{self._method} command table has no such code"
                    )
                if not lhark or code < 264:
                    count = code - 256 + _THRESHOLD
                elif code < 288:
                    low = (code - 260) >> 2
                    nbits -= low
                    count = (
                        ((4 + (code & 3)) << low)
                        + ((bits >> nbits) & ((1 << low) - 1))
                        + _THRESHOLD
                    )
                else:
                    count = 514
                if p_root:
                    entry = p_table[(bits >> (nbits - p_root)) & p_mask]
                    if entry < 0:
                        nbits -= p_root
                        entry = ~entry
                        sub = entry & 31
                        entry = p_table[
                            (entry >> 5) + ((bits >> (nbits - sub)) & ((1 << sub) - 1))
                        ]
                    nbits -= entry & 31
                    symbol = entry >> 5
                else:
                    symbol = p_table[0] >> 5
                if symbol >= limit:
                    raise CorruptionError(
                        f"{self._method} offset table has no such code"
                    )
                if symbol <= 1 or (lhark and symbol < 4):
                    distance = symbol + 1
                else:
                    if lhark:
                        low = (symbol - 2) >> 1
                        high = (2 + (symbol & 1)) << low
                    else:
                        low = symbol - 1
                        high = 1 << low
                    nbits -= low
                    distance = high + ((bits >> nbits) & ((1 << low) - 1)) + 1
                if distance > ring:
                    raise CorruptionError(
                        f"{self._method} match reaches {distance} bytes back; the "
                        f"window holds {ring}"
                    )
                start = len(out) - distance
                if count <= distance:
                    out += out[start : start + count]
                else:
                    # An overlapping match repeats the bytes at its source.
                    pattern = out[start:]
                    out += (pattern * ((count + distance - 1) // distance))[:count]
            self._bits, self._nbits = bits, nbits
            self._block_left = left
            self._left -= len(out) - before
            if stalled:
                break
        self._finish()


def decompressor(method: str, size: int) -> LhaPushDecoder:
    """The decoder of any LHA, ARJ or Zoo method this package decodes, for a member of
    ``size`` bytes: the twin of ``archivey_speedups.lzh.Decompressor``.

    ``method`` is an LHA method (``-lh1-``, ``-lh4-`` to ``-lh7-``, ``-lhx-``,
    ``-lk7-``, ``-lzs-``, ``-lz5-``), ``"arj"`` for ARJ's methods 1 to 3, ``"arj4"``
    for its method 4, or ``"zoo_lzw"`` for Zoo's method 1 (its method 2 is
    ``-lh5-``)."""
    if method in METHODS:
        return LzhDecoder(method, size)
    # The older methods build on this module.
    from archivey_legacy_formats.arj_fast_decoder import ArjFastDecoder
    from archivey_legacy_formats.lharc_decoder import DECODERS
    from archivey_legacy_formats.zoo_lzw_decoder import ZooLzwDecoder

    if method == "arj4":
        return ArjFastDecoder(size)
    if method == "zoo_lzw":
        return ZooLzwDecoder(size)
    make = DECODERS.get(method)
    if make is None:
        raise ValueError("no LZH method has that name")
    return make(size)


class Decompressor(Protocol):
    """What :class:`LzhReads` drives: :class:`LzhDecoder`, or the
    ``archivey.speedups.LzhDecompressor`` a reader asked for."""

    def decompress(
        self, data: bytes | bytearray | memoryview, max_length: int = -1
    ) -> bytes: ...

    def flush(self, max_length: int = -1) -> bytes: ...

    @property
    def eof(self) -> bool: ...

    @property
    def needs_input(self) -> bool: ...


class LzhReads:
    """``read(n)`` and ``read_head(n)`` over a decompressor fed from ``more``, which
    returns the next run of the member's stored bytes, or ``None`` at their end. A
    ``more`` that raises, an interrupt included, has taken nothing: its next call
    returns the same run.

    :meth:`read` decodes a whole chunk at a time for speed and keeps what it does not
    return; :meth:`read_head` decodes only what its bytes need, for a probe that reads
    a header and stops (the MacBinary check in a listing would otherwise pay for a
    chunk on every member)."""

    def __init__(
        self, decompressor: Decompressor, more: Callable[[], bytes | None]
    ) -> None:
        self._d = decompressor
        self._more = more
        self._ended = False
        self._held = b""
        # An interrupt stopped a call: stored bytes or output may be lost.
        self._lost = False
        self._more_raised = False

    def read_head(self, n: int) -> bytes:
        return self._take(n, n)

    def read(self, n: int) -> bytes:
        return self._take(n, _CHUNK)

    def _take(self, n: int, decode: int) -> bytes:
        if n <= 0:
            return b""
        if self._lost:
            raise ArchiveyUsageError(
                "an interrupt stopped an earlier read part-way: open the member again"
            )
        self._more_raised = False
        try:
            if not self._held:
                self._held = self._next(decode)
            data, self._held = self._held[:n], self._held[n:]
            return data
        except Exception:
            raise
        except BaseException:
            # An interrupt (Ctrl-C) can land after bytes left the decoder or ``_held``
            # and before the line that keeps them: reading on would skip them. One
            # that ``more`` raised took nothing, and may be the caller's own stop.
            self._lost = not self._more_raised
            raise

    def _next(self, want: int) -> bytes:
        """At most ``want`` bytes of output; ``b""`` only at the member's end."""
        d = self._d
        while not d.eof:
            if self._ended:
                return d.flush(want)
            if not d.needs_input:
                out = d.decompress(b"", want)
                if out:
                    return out
                continue
            try:
                data = self._more()
            except BaseException:
                self._more_raised = True
                raise
            if data is None:
                self._ended = True
            elif data:
                out = d.decompress(data, want)
                if out:
                    return out
        return b""


def back_to(view: BinaryIO, start: int) -> None:
    """Put ``view`` back where a read that an interrupt stopped began."""
    if view.tell() != start:
        view.seek(start)


class LzhStream(ReadStream):
    """The decoded bytes of one member of ``size`` bytes, whose stored bytes are
    ``view``. ``make`` is :func:`decompressor`, or the ``lzh`` kernel's factory."""

    # close() reads these, even after a failed __init__.
    _view: BinaryIO | None = None
    _closer: Callable[[], None] | None = None

    def __init__(
        self, view: BinaryIO, method: str, size: int, make: LzhFactory
    ) -> None:
        self._view = view
        self._pos = 0
        self._push = make(method, size)
        self._closer = self._push.close
        self._decoder = LzhReads(self._push, self._more)

    def _more(self) -> bytes | None:
        assert self._view is not None
        start = self._pos
        try:
            data = self._view.read(_CHUNK)
            self._pos = start + len(data)
            return data or None
        except Exception:
            raise
        except BaseException:
            back_to(self._view, start)
            self._pos = start
            raise

    def read_head(self, n: int) -> bytes:
        """Up to ``n`` bytes, decoding no more than they need."""
        return self._decoder.read_head(n)

    @override
    def read(self, n: int = -1, /) -> bytes:
        return self._decoder.read(n)

    @override
    def close(self) -> None:
        if self._closer is not None:
            # Gives back the decoder child an archivey-speedups decompressor runs in.
            closer, self._closer = self._closer, None
            closer()
        if self._view is not None:
            self._view.close()
        super().close()
