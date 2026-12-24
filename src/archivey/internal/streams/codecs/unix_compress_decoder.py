"""Unix ``compress`` (``.Z``, LZW) decoded in Python: the decoder
:class:`~.unix_compress_codec.UnixCompressHandler` uses when archivey-speedups' ``lzw``
kernel cannot run (``CodecCall.speedup``), and archivey-speedups' Python twin.

:class:`Decompressor` has the kernel's interface
(:class:`archivey.speedups.LzwDecompressor`): the :class:`lzma.LZMADecompressor`
interface plus ``flush()``, since the format has no end marker, and the CLEAR codes it
passed. :class:`LzwState` decodes. ZIP's Shrink decoder shares the long-entry layout
(:func:`_expand`).

This module uses public archivey names only, as a codec outside archivey would: it
leaves core with the ``.Z`` codec (``openspec/changes/plugin-platform``).

The LZW kernel is adapted from `uncompresspy` (https://github.com/kYwzor/uncompresspy),
Copyright (c) 2025 Tiago Gomes, used under the BSD 3-Clause License (see the notice at
the bottom of this file).
"""

from __future__ import annotations

from collections.abc import Sequence

from archivey.exceptions import CorruptionError, UnsupportedFeatureError

_INITIAL_CODE_WIDTH = 9
_MAX_CODE_WIDTH = 16  # classic compress / ncompress format ceiling
_INITIAL_MASK = 2**_INITIAL_CODE_WIDTH - 1
_CLEAR_CODE = 256
_MAGIC_BYTE0 = 0x1F
_MAGIC_BYTE1 = 0x9D
_BLOCK_MODE_FLAG = 0x80
_CODE_WIDTH_FLAG = 0x1F
_RESERVED_FLAGS = 0x60
_HEADER_SIZE = 3
_MAGIC = bytes([_MAGIC_BYTE0, _MAGIC_BYTE1])

# Dictionary entry representation. An LZW entry is its prefix entry plus one byte, so
# storing every entry as its full expansion costs up to ~65 536**2 / 2 bytes (2 GiB) at
# 16 bits, and a long zero run builds that shape. An entry up to _MAX_FLAT_ENTRY bytes
# is stored flat in the dictionary list as bytes. A longer one is stored there as a
# (base code, tail) link meaning "the expansion of base, then tail". The tail grows to
# _MAX_ENTRY_TAIL bytes before a new link starts from the previous code, so every link
# but the first in a walk carries a full tail: rebuilding an entry takes about one step
# per 128 bytes of it. With CPython object overhead the dictionary stays under about
# 19 MiB: a full table of flat 256-byte entries measures 18.5 to 18.8 MiB on CPython
# 3.11 to 3.14 (up to 20.3 MiB on a free-threaded build, whose object headers are
# larger), and a full table of links with full tails about 14 MiB. Links sit in the list
# itself, not in a side dict keyed by code: that saves a dict slot and a key object per
# long entry, and decoded the all-links table about 1.3x faster. The price is an
# isinstance check per code (about 16 ns more than a truthiness test), which stayed
# within noise on ordinary compress files.
#
# The two caps trade speed against that bound. Shorter tails mean more Python steps per
# output byte: one-byte links rebuilt 64 KiB entries at about 18 MB/s, against about
# 1.6 GB/s at 128. Longer tails or a higher flat cap raise the worst case: 256-byte
# tails measured 26 MiB.
_MAX_FLAT_ENTRY = 256
_MAX_ENTRY_TAIL = 128


_Entry = bytes | tuple[int, bytes]

# A 9-bit stream comes in two layouts once its table fills. The original compress (4.0,
# 1985) and BSD's, which GNU gzip, ncompress 5.0's reader and 7-Zip 26.05 follow, pad to
# the end of the group of eight codes and write 10-bit codes until the next CLEAR; the
# values stay below 512. ncompress 4.2 to 5.0 (and its unreleased fix, 3303f31) keep
# 9-bit codes, which unar and 7-Zip up to 26.04 read. After a CLEAR both start again at
# 9 bits. Nothing in the header says which, so the decoder reads the next
# _NINE_BIT_PROBE_BYTES both ways (_nine_bit_layout_breaks) and looks for a code that
# layout could not write: in the original layout, a 10-bit code with bit 9 set; in
# either, after a CLEAR, a first code that is not a literal or a code past the next free
# one. Every ncompress stream measured without a CLEAR broke the 10-bit reading within
# seven codes. The layout that does not break wins; if both do, the one that held out
# longer. If neither does, a CLEAR decides: a reading that went through one and then met
# at least _NINE_BIT_CLEAR_EVIDENCE codes above 256, all within the growing table, and
# more than the other reading did, wins. Literals count for nothing, as a reading one
# byte off from the real padding end turns literals into other literals. Otherwise the
# original layout wins. A source that ends first is decided on what it has.
_NINE_BIT_PROBE_BYTES = 64
_NINE_BIT_CLEAR_EVIDENCE = 4


def _expand(dictionary: Sequence[_Entry | None], link: tuple[int, bytes]) -> bytes:
    """Rebuild a long entry by walking its links back to a flat entry.

    A link's base is always a code that was output, so the walk never meets block
    mode's CLEAR placeholder. A base that did would end the walk at that b"" and
    silently drop the prefix, not raise.

    ZIP's Shrink decoder shares this layout, and its table also holds None for a free
    slot or one that walks its parents. A link's base there is the parent, or an
    ancestor, of a live slot, and a partial clear frees only slots with no children,
    so the walk never meets None either; one that did is refused as corrupt.
    """
    base, tail = link
    parts = [tail]
    while isinstance(head := dictionary[base], tuple):
        base, tail = head
        parts.append(tail)
    if head is None:
        raise CorruptionError("LZW code table links to a free code")
    parts.append(head)
    parts.reverse()
    return b"".join(parts)


def _parse_header(header: bytes) -> tuple[int, bool]:
    """Validate the 3-byte ``.Z`` header → ``(max_width, block_mode)``."""
    if len(header) < _HEADER_SIZE:
        raise CorruptionError("unix-compress (.Z) stream is too short (missing header)")
    if header[0] != _MAGIC_BYTE0 or header[1] != _MAGIC_BYTE1:
        raise CorruptionError(
            f"unix-compress (.Z) magic mismatch (expected {_MAGIC_BYTE0:02x} "
            f"{_MAGIC_BYTE1:02x}, got {header[0]:02x} {header[1]:02x})"
        )
    flag_byte = header[2]
    reserved = flag_byte & _RESERVED_FLAGS
    if reserved:
        raise UnsupportedFeatureError(
            f"unix-compress (.Z) header has unknown reserved flags "
            f"(0x{reserved:02x} in flag byte 0x{flag_byte:02x}); a damaged header "
            "reads the same way"
        )
    max_width = flag_byte & _CODE_WIDTH_FLAG
    if max_width < _INITIAL_CODE_WIDTH:
        raise CorruptionError(
            f"unix-compress (.Z) max code width {max_width} is below the minimum "
            f"of {_INITIAL_CODE_WIDTH}"
        )
    if max_width > _MAX_CODE_WIDTH:
        # gzip and ncompress: "compressed with 17 bits, can only handle 16 bits".
        raise UnsupportedFeatureError(
            f"unix-compress (.Z) max code width {max_width} is not supported: "
            f"decoders handle up to {_MAX_CODE_WIDTH} bits; a damaged header reads the "
            "same way"
        )
    block_mode = bool(flag_byte & _BLOCK_MODE_FLAG)
    return max_width, block_mode


class LzwState:
    """Push LZW decoder: ``feed`` / ``flush`` → ``(bytes, segment_units)``.

    Each CLEAR ends a segment unit ``(decompressed_size, compressed_size)`` measured
    from the previous CLEAR (or from just after the header). :class:`Decompressor`
    turns them into offsets.

    Format errors raise :class:`CorruptionError` directly (same pattern as native
    xz/lzip). Unknown reserved header flags and a maximum code width over 16 raise
    :class:`UnsupportedFeatureError`.
    A 9-bit stream whose table fills is read in one of two layouts, described with the
    probe that picks between them above ``_NINE_BIT_PROBE_BYTES``. ``nine_bit_widens``
    fixes the layout instead (a recreated decoder keeps the one the stream was read
    with).

    At EOF, :attr:`truncation` names the evidence of a cut when there is some: a source
    that ended inside the header, inside a CLEAR's realignment padding, or with nonzero
    leftover bits after the last complete code. Zero leftover bits are normal for
    finished streams, so a cut that leaves only those stays undetectable.
    """

    def __init__(
        self,
        *,
        max_width: int | None = None,
        block_mode: bool | None = None,
        nine_bit_widens: bool | None = None,
    ) -> None:
        self._buf = bytearray()
        self._nine_bit_widens = nine_bit_widens
        # Set when a 9-bit table filled and the layout step has not run yet.
        self._at_nine_bit_fill = False
        self._finished = False
        self._truncation: str | None = None
        self._header_params: tuple[int, bool] | None = None
        self._need_header = max_width is None
        self._seg_comp = 0
        self._seg_decomp = 0
        self._pending_skip = 0
        self._skip_may_end_at = 0
        self._skip_reason = "after a CLEAR"
        # The output of the step being decoded, so a step that raises can hand back
        # what it decoded first; the error then raises from the next call
        # (``_raise_after``).
        self._step_output = bytearray()
        self._raise_after: CorruptionError | None = None
        if not self._need_header:
            assert max_width is not None and block_mode is not None
            self._init_dictionary(max_width, block_mode)
            self._header_params = (max_width, block_mode)

    @property
    def header_params(self) -> tuple[int, bool] | None:
        """``(max_width, block_mode)`` once the header is known, else ``None``."""
        return self._header_params

    @property
    def nine_bit_widens(self) -> bool | None:
        """Whether a full 9-bit table moves to 10-bit codes; ``None`` until known."""
        return self._nine_bit_widens

    @property
    def truncated(self) -> bool:
        """True after ``flush`` when the stream shows evidence of being cut short."""
        return self._truncation is not None

    @property
    def truncation(self) -> str | None:
        """After ``flush``, what showed the stream was cut short, else ``None``."""
        return self._truncation

    def feed(
        self, data: bytes, max_length: int = -1
    ) -> tuple[bytes, list[tuple[int, int]]]:
        if self._finished:
            return b"", []
        self._buf.extend(data)
        return self._process(eof=False, max_length=max_length)

    def queue(self, data: bytes) -> None:
        """Take ``data`` as input without decoding any of it yet."""
        if not self._finished:
            self._buf.extend(data)

    @property
    def held_input(self) -> int:
        """Input bytes taken and not decoded yet."""
        return len(self._buf)

    def flush(self) -> tuple[bytes, list[tuple[int, int]]]:
        out, units = self._process(eof=True, max_length=-1)
        if self._pending_skip and self._pending_skip != self._skip_may_end_at:
            # A compressor writes realignment padding in full, so a source that ends
            # while padding is still owed was cut inside it. The one exception: padding
            # at a width bump is written only when another code follows, so a stream
            # may end there with none of it.
            self._truncation = (
                f"it ends {self._pending_skip} byte(s) short of the padding "
                f"{self._skip_reason}"
            )
        # Finished compressors zero-pad the last incomplete code slot. Nonzero leftover
        # bits are a best-effort truncation / corrupt-padding signal (exact mid-code
        # cuts that leave only zero bits remain undetectable — no length trailer).
        elif self._header_params is not None and self._bits_in_buffer > 0:
            leftover = self._bit_buffer & ((1 << self._bits_in_buffer) - 1)
            if leftover:
                self._truncation = (
                    "nonzero leftover bits after the last complete LZW code"
                )
        if self._header_params is not None:
            del self._dictionary[self._starting_code :]
        self._finished = True
        return out, units

    def is_finished(self) -> bool:
        # The final pass may hand back bytes and hold the error it met after them:
        # the stream is not finished until that error has raised.
        return self._finished and self._raise_after is None

    @property
    def needs_input(self) -> bool:
        """False only when ``feed(b"")`` can make progress without new input.

        That is: a complete header is buffered but not yet parsed, or any bytes are
        buffered after it. Every buffered byte past the header either feeds the bit
        buffer or pays down CLEAR padding, so both count as progress. A partial header,
        padding still owed with nothing buffered, or a full 9-bit table whose layout
        probe is not all buffered yet, needs more input.
        """
        if self._finished:
            return True
        if self._need_header:
            return len(self._buf) < _HEADER_SIZE
        if self._at_nine_bit_fill and self._nine_bit_widens is None:
            pad = -self._bytes_in_era % _INITIAL_CODE_WIDTH
            return len(self._buf) < pad + _NINE_BIT_PROBE_BYTES
        return not self._buf

    def _init_dictionary(self, max_width: int, block_mode: bool) -> None:
        self._max_width = max_width
        self._block_mode = block_mode
        self._dictionary: list[_Entry] = [i.to_bytes() for i in range(256)]
        if block_mode:
            self._dictionary.append(b"")
        self._starting_code = len(self._dictionary)
        self._next_code = self._starting_code
        self._bit_buffer = 0
        self._bits_in_buffer = 0
        self._prev_entry: bytes | None = None
        self._prev_code = 0
        self._code_width = _INITIAL_CODE_WIDTH
        self._current_mask = _INITIAL_MASK
        self._bytes_in_era = 0
        # Counts the era's codes toward `codes_per_era` (2 ** (width - 1)). 9-bit codes
        # end once free code 512 is used. In both modes the first code adds no entry. Block
        # mode starts free codes at 257, so it spends 255 entries plus that code: 256
        # codes. Without block mode free codes start at 256, so the first era is 257
        # codes, and starting at -1 absorbs the extra one. Later eras have no code that
        # adds no entry, so they are 2 ** (width - 1) codes in both modes.
        self._codes_in_era = 0 if block_mode else -1
        self._pending_skip = 0
        self._skip_may_end_at = 0
        self._skip_reason = "after a CLEAR"

    def _process(
        self, *, eof: bool, max_length: int = -1
    ) -> tuple[bytes, list[tuple[int, int]]]:
        # Each step's output is kept as it comes and joined once: almost every call
        # is one step, ``b"".join`` hands a lone piece back without copying it, and a
        # step can be megabytes (a run of zeros), so staging it in a ``bytearray`` and
        # copying it out again would cost two more passes over those bytes.
        #
        # A corrupt code hands back the bytes decoded before it, and the error raises
        # from the next call: a caller that reads the decoder in calls of a fixed
        # output size then gets every byte before the damage, as it would from calls
        # of any other size (``dev-docs/topics/member-streams.md`` §2).
        if self._raise_after is not None:
            raise self._raise_after
        parts: list[bytes] = []
        got = 0
        units: list[tuple[int, int]] = []
        # A 9-bit table fill ends a step; settle its layout and go on while the buffer
        # and the budget allow.
        while not self._at_nine_bit_fill or self._settle_nine_bit_fill(eof):
            if parts and 0 <= max_length <= got:
                break
            try:
                more, more_units = self._process_step(
                    eof=eof,
                    max_length=-1 if max_length < 0 else max_length - got,
                )
            except CorruptionError as exc:
                parts.append(bytes(self._step_output))
                if not any(parts):
                    raise
                self._raise_after = exc
                return b"".join(parts), units
            parts.append(more)
            got += len(more)
            units += more_units
            if not self._at_nine_bit_fill:
                break
        return b"".join(parts), units

    def _settle_nine_bit_fill(self, eof: bool) -> bool:
        """Apply the layout at a full 9-bit table; False while the probe needs input."""
        widens = self._nine_bit_widens
        pad = -self._bytes_in_era % _INITIAL_CODE_WIDTH
        if widens is None:
            if len(self._buf) < pad + _NINE_BIT_PROBE_BYTES and not eof:
                return False
            window = bytes(self._buf[: pad + _NINE_BIT_PROBE_BYTES])
            ten, ten_checked = self._nine_bit_layout_breaks(window, widens=True)
            nine, nine_checked = self._nine_bit_layout_breaks(window, widens=False)
            if ten is not None and nine is not None:
                widens = ten >= nine
            elif ten is not None or nine is not None:
                widens = ten is None
            elif (
                max(ten_checked, nine_checked) >= _NINE_BIT_CLEAR_EVIDENCE
                and ten_checked != nine_checked
            ):
                # Both readings hold. Non-literal codes after a CLEAR are the strong
                # evidence: each must stay within a table that grows one entry per code.
                widens = ten_checked > nine_checked
            else:
                widens = True
            if widens and len(window) < pad + _NINE_BIT_PROBE_BYTES:
                # The source ends inside the probe. A writer stops at the byte holding
                # its last code's final bit, so a whole byte left over after the last
                # 10-bit code, or padding cut short, rules the 10-bit reading out.
                tail = len(window)
                widens = (tail == 0 or tail >= pad) and (tail - pad) * 8 % 10 != 8
            self._nine_bit_widens = widens
        self._at_nine_bit_fill = False
        if not widens:
            return True
        # As at any width increase: pad to the end of the group of eight codes, drop the
        # rest of the byte's bits, and start a 10-bit era. The table stays at 511: the
        # next free code moves past the 10-bit mask, so no code adds an entry and code
        # 512, which has none, is an invalid code rather than a KwKwK one.
        if pad:
            skip = min(pad, len(self._buf))
            del self._buf[:skip]
            self._seg_comp += pad
            if skip < pad:
                self._pending_skip = pad - skip
                self._skip_may_end_at = pad if skip == 0 else 0
                self._skip_reason = "at a code-width increase"
        self._code_width = _INITIAL_CODE_WIDTH + 1
        self._current_mask = (1 << self._code_width) - 1
        self._next_code = self._current_mask + 1
        self._bit_buffer = 0
        self._bits_in_buffer = 0
        self._bytes_in_era = 0
        self._codes_in_era = 0
        return True

    def _nine_bit_layout_breaks(
        self, window: bytes, *, widens: bool
    ) -> tuple[int | None, int]:
        """How many codes of ``window`` one 9-bit layout reads before one it could not
        have written (None if none), and how many codes above 256 it read after a CLEAR.

        ``window`` starts right after the code that filled the table. The 10-bit
        reading skips the group padding and the bits left in the current byte; the
        9-bit reading goes on from them. Only codes and table sizes are followed, not
        the table's contents. A CLEAR realigns and restarts at 9 bits as in
        :meth:`_process_step`, and the walk stops at the next width increase.
        """
        block_mode = self._block_mode
        if widens:
            pad = -self._bytes_in_era % _INITIAL_CODE_WIDTH
            pos, bits, nbits, era_bytes = pad, 0, 0, 0
            width, next_code = _INITIAL_CODE_WIDTH + 1, 1 << _INITIAL_CODE_WIDTH
        else:
            pos, bits, nbits = 0, self._bit_buffer, self._bits_in_buffer
            era_bytes = self._bytes_in_era
            width, next_code = _INITIAL_CODE_WIDTH, 1 << _INITIAL_CODE_WIDTH
        era_codes, after_clear, codes, checked = 0, False, 0, 0
        while True:
            while nbits < width:
                if pos >= len(window):
                    return None, checked
                bits |= window[pos] << nbits
                nbits += 8
                pos += 1
                era_bytes += 1
            code = bits & ((1 << width) - 1)
            bits >>= width
            nbits -= width
            if code >> _INITIAL_CODE_WIDTH and width > _INITIAL_CODE_WIDTH:
                return codes, checked
            if after_clear and (
                code > next_code or (era_codes == 0 and code > _CLEAR_CODE)
            ):
                return codes, checked
            codes += 1
            checked += after_clear and code > _CLEAR_CODE
            if code == _CLEAR_CODE and block_mode:
                i = era_bytes - 1
                if advanced := i % width:
                    i += width - advanced
                pos += i - era_bytes
                bits = nbits = era_bytes = era_codes = 0
                width, next_code, after_clear = (
                    _INITIAL_CODE_WIDTH,
                    _CLEAR_CODE + 1,
                    True,
                )
                continue
            if after_clear:
                if era_codes:
                    next_code += 1
                era_codes += 1
                if next_code > _INITIAL_MASK:
                    return None, checked

    def _process_step(
        self, *, eof: bool, max_length: int = -1
    ) -> tuple[bytes, list[tuple[int, int]]]:
        output = self._step_output = bytearray()
        units: list[tuple[int, int]] = []

        if self._need_header:
            if len(self._buf) < _HEADER_SIZE:
                if eof:
                    # An empty source is not a valid empty .Z (zcat refuses it too).
                    # Nothing, or the start of the magic, is a cut-short header;
                    # anything else was never a .Z stream.
                    head = bytes(self._buf)
                    if head != _MAGIC[: len(head)]:
                        raise CorruptionError(
                            "unix-compress (.Z) stream is too short (missing header)"
                        )
                    self._truncation = "it ends inside the 3-byte header"
                return b"", []
            header = bytes(self._buf[:_HEADER_SIZE])
            del self._buf[:_HEADER_SIZE]
            max_width, block_mode = _parse_header(header)
            self._init_dictionary(max_width, block_mode)
            self._header_params = (max_width, block_mode)
            self._need_header = False

        if self._pending_skip:
            skip = min(self._pending_skip, len(self._buf))
            del self._buf[:skip]
            self._pending_skip -= skip
            if self._pending_skip:
                return b"", []

        # Local aliases — hot path (same trick as uncompresspy, ~2x).
        # The buffer is not resized until the del after the loop, so read its length
        # once.
        buf = self._buf
        buf_end = len(buf)
        bit_buffer = self._bit_buffer
        bits_in_buffer = self._bits_in_buffer
        code_width = self._code_width
        current_mask = self._current_mask
        next_code = self._next_code
        prev_entry = self._prev_entry
        prev_code = self._prev_code
        prev_len = len(prev_entry) if prev_entry is not None else 0
        # Only the flat cap is read for every new entry; _MAX_ENTRY_TAIL is read only on
        # the long-entry branch, so it stays a module global.
        max_flat_entry = _MAX_FLAT_ENTRY
        dictionary = self._dictionary
        max_width = self._max_width
        # The width past which no era ends. A 9-bit stream's era also ends at a full
        # table unless it is known to keep 9-bit codes; the layout step takes it there.
        width_limit = max_width
        if max_width == _INITIAL_CODE_WIDTH and self._nine_bit_widens is not False:
            width_limit += 1
        block_mode = self._block_mode
        starting_code = self._starting_code
        seg_comp = self._seg_comp
        seg_decomp = self._seg_decomp
        # Bytes/codes since the last CLEAR or code-width bump (era start). uncompresspy
        # reads one era-block of size code_width * 2**(code_width-4) at a time; we process
        # push chunks byte-by-byte but keep the same alignment and width-bump rules.
        bytes_in_era = self._bytes_in_era
        codes_in_era = self._codes_in_era
        codes_per_era = 1 << (code_width - 1)

        buf_i = 0
        budget_hit = False
        while buf_i < buf_end:
            cur_byte = buf[buf_i]
            buf_i += 1
            bytes_in_era += 1
            bit_buffer += cur_byte << bits_in_buffer
            bits_in_buffer += 8
            seg_comp += 1

            cleared = False
            while bits_in_buffer >= code_width:
                code = bit_buffer & current_mask
                bit_buffer >>= code_width
                bits_in_buffer -= code_width
                codes_in_era += 1

                if code == _CLEAR_CODE and block_mode:
                    # Realign to the next code_width-byte boundary within this era,
                    # then unread the remainder (in-memory stand-in for file.seek).
                    # bytes_in_era is the 1-based count of bytes consumed in the era;
                    # uncompresspy's `i` is 0-based within the current read chunk, which
                    # always starts at an era boundary — so i == bytes_in_era - 1.
                    i = bytes_in_era - 1
                    if advanced := i % code_width:
                        i += code_width - advanced
                    era_start = buf_i - bytes_in_era
                    target = era_start + i
                    # Padding forward, or re-read the CLEAR-completing byte when it
                    # already sits on a code_width boundary (matches uncompresspy).
                    if target > buf_i:
                        seg_comp += target - buf_i
                    elif target < buf_i:
                        seg_comp -= buf_i - target
                    units.append((seg_decomp, seg_comp))
                    seg_comp = 0
                    seg_decomp = 0
                    del dictionary[starting_code:]
                    next_code = starting_code
                    code_width = _INITIAL_CODE_WIDTH
                    current_mask = _INITIAL_MASK
                    bit_buffer = 0
                    bits_in_buffer = 0
                    prev_entry = None
                    bytes_in_era = 0
                    codes_in_era = 0
                    codes_per_era = 1 << (code_width - 1)
                    if target > buf_end:
                        # CLEAR realignment extends past this feed — skip the rest
                        # of the padding at the start of the next feed.
                        self._pending_skip = target - buf_end
                        self._skip_may_end_at = 0
                        self._skip_reason = "after a CLEAR"
                        buf_i = buf_end
                    else:
                        buf_i = target
                    cleared = True
                    break

                try:
                    entry = dictionary[code]
                except IndexError:
                    if code == next_code:
                        if prev_entry is None:
                            # First code after CLEAR/start must be a literal; KwKwK
                            # needs a previous entry. Corrupt or non-block-mode abuse.
                            raise CorruptionError(
                                f"unix-compress (.Z) invalid code {code} "
                                "(expected a literal)"
                            ) from None
                        entry = prev_entry + prev_entry[:1]
                    else:
                        raise CorruptionError(
                            f"unix-compress (.Z) invalid code {code} in bitstream"
                        ) from None

                if isinstance(entry, tuple):
                    # A long entry. Entries never change once written, so a repeated
                    # code reuses the expansion it produced last time instead of
                    # walking again.
                    if code == prev_code and prev_entry is not None:
                        entry = prev_entry
                    else:
                        entry = _expand(dictionary, entry)
                output += entry
                entry_len = len(entry)
                seg_decomp += entry_len

                if next_code <= current_mask and prev_entry is not None:
                    if prev_len < max_flat_entry:
                        dictionary.append(prev_entry + entry[:1])
                    else:
                        # Long: extend the previous entry's tail while it has room,
                        # else start a new link from the previous code. prev_code
                        # always indexes a live entry: a CLEAR sets prev_entry to
                        # None, so this branch waits for a fresh code, and a KwKwK
                        # code equals next_code <= current_mask, so its entry was
                        # appended in the same iteration.
                        link = dictionary[prev_code]
                        if isinstance(link, tuple) and len(link[1]) < _MAX_ENTRY_TAIL:
                            base, tail = link
                            dictionary.append((base, tail + entry[:1]))
                        else:
                            dictionary.append((prev_code, entry[:1]))
                    next_code += 1

                prev_entry = entry
                prev_code = code
                prev_len = entry_len

                if codes_in_era >= codes_per_era and code_width < width_limit:
                    if code_width == max_width:
                        # A full 9-bit table: the layout step decides what follows.
                        self._at_nine_bit_fill = True
                        budget_hit = True
                        break
                    # The writer pads to the end of the current group of eight codes.
                    # Eight codes of width `code_width` are exactly `code_width` bytes,
                    # so a group boundary is a multiple of `code_width` bytes from the
                    # era start. A block-mode era is a whole number of groups, so this
                    # skips nothing there; without block mode the first era is one
                    # code longer.
                    if pad := -bytes_in_era % code_width:
                        seg_comp += pad
                        if buf_i + pad > buf_end:
                            self._pending_skip = buf_i + pad - buf_end
                            # Only a source that stops before any of the padding
                            # ends here legitimately; part of it means a cut.
                            self._skip_may_end_at = pad if buf_i == buf_end else 0
                            self._skip_reason = "at a code-width increase"
                            buf_i = buf_end
                        else:
                            buf_i += pad
                    code_width += 1
                    current_mask = (1 << code_width) - 1
                    bit_buffer = 0
                    bits_in_buffer = 0
                    bytes_in_era = 0
                    codes_in_era = 0
                    codes_per_era = 1 << (code_width - 1)
                    # Remainder bits from the current byte are discarded (matches
                    # uncompresspy clearing the bit buffer at a width bump).
                    break

                if max_length >= 0 and len(output) >= max_length:
                    budget_hit = True
                    break

            if cleared:
                continue
            if budget_hit:
                break

        del buf[:buf_i]

        self._bit_buffer = bit_buffer
        self._bits_in_buffer = bits_in_buffer
        self._code_width = code_width
        self._current_mask = current_mask
        self._next_code = next_code
        self._prev_entry = prev_entry
        self._prev_code = prev_code
        self._seg_comp = seg_comp
        self._seg_decomp = seg_decomp
        self._bytes_in_era = bytes_in_era
        self._codes_in_era = codes_in_era
        return bytes(output), units


def _raw_bytes(data: bytes | bytearray | memoryview) -> bytes:
    """The bytes of ``data`` in order, as the kernel copies them from any buffer: a
    view of wider items or with a stride gives its bytes, not its items. The buffer
    itself is read, never ``__bytes__``; anything but a buffer raises ``memoryview``'s
    ``TypeError``, as the kernel does."""
    return data if type(data) is bytes else memoryview(data).tobytes()


def _take(held: memoryview, n: int) -> bytes:
    """The first ``n`` bytes of ``held``: the bytes object under it when that is all of
    it, so a step's whole output (up to a megabyte of a zero run) is not copied again."""
    whole = held.obj
    if n == len(held) and type(whole) is bytes and len(whole) == n:
        return whole
    return bytes(held[:n])


class Decompressor:
    """An LZW stream decoder. ``max_width`` and ``block_mode`` describe a stream
    without its 3-byte header (both or neither); ``nine_bit_widens`` fixes the layout
    a full 9-bit table takes (``None``: probe the stream).

    ``max_length`` bounds what each call returns, ``flush()`` included. A bad code
    after some output returns the bytes decoded before it, and the error raises from
    the next call."""

    __slots__ = (
        "_clear_at",
        "_clear_offsets",
        "_fed",
        "_flushed",
        "_header_in_stream",
        "_held",
        "_state",
        "total_out",
    )

    def __init__(
        self,
        *,
        max_width: int | None = None,
        block_mode: bool | None = None,
        nine_bit_widens: bool | None = None,
    ) -> None:
        # As in the package, ``max_width`` needs ``block_mode``, and a lone
        # ``block_mode`` is ignored (the header is read from the stream).
        if max_width is not None and block_mode is None:
            raise ValueError(
                "give block_mode with max_width (a stream without its header)"
            )
        if max_width is not None and not 9 <= max_width <= 16:
            raise ValueError("max_width is outside 9 to 16")
        self._state = LzwState(
            max_width=max_width,
            block_mode=block_mode if max_width is not None else None,
            nine_bit_widens=nine_bit_widens,
        )
        # Output decoded past the last call's ``max_length``.
        self._held = memoryview(b"")
        self._flushed = False
        self._header_in_stream = max_width is None
        # Where the last CLEAR's segment ends: (input, output) offsets.
        self._clear_at = (0, 0)
        self._clear_offsets: list[tuple[int, int]] = []
        self._fed = 0  # bytes passed to decompress()
        self.total_out = 0

    # ── Properties ───────────────────────────────────────────────────────────────────

    @property
    def eof(self) -> bool:
        return self._flushed and self._state.is_finished() and not self._held

    @property
    def needs_input(self) -> bool:
        return not self._flushed and not self._held and self._state.needs_input

    @property
    def unused_data(self) -> bytes:
        # The stream ends where its input ends: nothing follows it.
        return b""

    @property
    def truncation(self) -> str | None:
        """After ``flush()``, what showed that the stream was cut short, else
        ``None``."""
        return self._state.truncation

    @property
    def header_params(self) -> tuple[int, bool] | None:
        """The header's maximum code width and block mode, once read (or as given)."""
        return self._state.header_params

    @property
    def nine_bit_widens(self) -> bool | None:
        return self._state.nine_bit_widens

    @property
    def clear_offsets(self) -> list[tuple[int, int]]:
        """The CLEAR codes the last call passed, as (input offset, output offset)
        pairs counted as ``total_in`` and ``total_out`` count: where a decoder made
        with this stream's ``header_params`` can start with a fresh dictionary. Each
        call reports only its own."""
        return list(self._clear_offsets)

    @property
    def total_in(self) -> int:
        """Input bytes used: those passed in, less what the decoder holds undecoded."""
        return self._fed - self._state.held_input

    # ── Decoding ─────────────────────────────────────────────────────────────────────

    def decompress(
        self, data: bytes | bytearray | memoryview, max_length: int = -1
    ) -> bytes:
        if self.eof:
            raise EOFError("End of stream already reached")
        if self._flushed:
            raise ValueError("decompress() after flush()")
        data = _raw_bytes(data)
        self._clear_offsets = []
        first: list[tuple[int, int]] = []
        if data:
            state = self._state
            self._fed += len(data)
            if self._held:
                # Output from an earlier call is still owed: queue the input and
                # decode no more until it drains.
                state.queue(data)
            else:
                # A feed with no room decodes at most one entry: mostly it queues.
                out, units = state.feed(data, 0)
                self._held = memoryview(out)
                self._note_units(units)
            first = self._clear_offsets
            self._clear_offsets = []
        out = self._produce(max_length)
        self._clear_offsets = first + self._clear_offsets
        return out

    def close(self) -> None:
        """Nothing to give back: this decoder runs in this process."""

    def flush(self, max_length: int = -1) -> bytes:
        """Mark the end of the input and return the rest of the output, at most
        ``max_length`` bytes a call; ``eof`` is true once all of it is returned."""
        self._flushed = True
        return self._produce(max_length)

    def _note_units(self, units: list[tuple[int, int]]) -> None:
        if (
            self._clear_at == (0, 0)
            and self._header_in_stream
            and self._state.header_params is not None
        ):
            self._clear_at = (_HEADER_SIZE, 0)
        comp, decomp = self._clear_at
        for unit_decomp, unit_comp in units:
            comp += unit_comp
            decomp += unit_decomp
            self._clear_offsets.append((comp, decomp))
        self._clear_at = (comp, decomp)

    def _step(self, budget: int) -> bytes:
        """One decoder step: decode under ``budget``, or after ``flush()`` with less
        than one code left, run the final pass."""
        state = self._state
        if self._flushed and state.needs_input:
            out, units = state.flush()
        else:
            before = state.held_input
            out, units = state.feed(b"", budget)
            if self._flushed and not out and state.held_input == before:
                # Nothing moved: what is left is the final pass's to finish.
                more, more_units = state.flush()
                out, units = more, units + more_units
        self._note_units(units)
        return out

    def _produce(self, max_length: int) -> bytes:
        """Up to ``max_length`` bytes: held output first, then what the decoder
        decodes."""
        want = -1 if max_length < 0 else max_length
        self._clear_offsets = []
        parts: list[bytes] = []
        got = 0
        state = self._state
        while True:
            held = self._held
            if held:
                n = len(held) if want < 0 else min(len(held), want - got)
                parts.append(_take(held, n))
                got += n
                self._held = held[n:]
            if 0 <= want <= got:
                break
            done = state.is_finished() if self._flushed else state.needs_input
            if done:
                break
            try:
                more = self._step(-1 if want < 0 else want - got)
            except CorruptionError:
                if got:
                    # The bytes before the error come first; it raises again next.
                    break
                raise
            self._held = memoryview(more)
            if not more and not self._flushed:
                break
        out = b"".join(parts)
        self.total_out += len(out)
        return out


# ---------------------------------------------------------------------------
# BSD 3-Clause License notice for the adapted LZW kernel (from uncompresspy)
# ---------------------------------------------------------------------------
#
# Copyright (c) 2025, Tiago Gomes
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice, this
#    list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# 3. Neither the name of the copyright holder nor the names of its
#    contributors may be used to endorse or promote products derived from
#    this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
