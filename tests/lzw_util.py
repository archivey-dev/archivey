"""An encoder for Unix compress (``.Z``) streams that no installed tool writes."""

from __future__ import annotations

# 7-Zip 26.05 added a 9-bit path "compatible with the original Z decoder": once a 9-bit
# table fills, it skips the code-group padding and reads codes 10 bits wide (values stay
# below 512), as compress 4.0 writes them. 7-Zip up to 26.04 keeps 9-bit codes, the
# layout ncompress 4.2 to 5.0 writes. archivey reads both (``unix-compress.md`` §3), so
# each 7-Zip checks the layout it reads.
SEVEN_ZIP_WIDENS_NINE_BITS = (26, 5)


def lzw_compress(
    data: bytes,
    max_bits: int,
    *,
    block_mode: bool = False,
    clear_every: int = 0,
    table_limit: int | None = None,
    nine_bit_widens: bool = False,
) -> bytes:
    """An LZW encoder for ``compress`` streams, without block mode by default.

    Without block mode is the ``compress -C`` layout, which ncompress 5.0 dropped, so
    no installed tool writes these. Free codes start at 256. Before each code, the
    writer widens once the next free code passes the current width's largest code plus
    one (ncompress's ``extcode``), padding the current group of eight codes first.
    Nothing pads after the last code.

    This widens at the same code as ``_lzw_non_block_mode_run`` in
    archivey-legacy-formats' ``test_unix_compress.py``, whose condition is one lower
    only because it checks after emitting a code rather than before. Code 258 is the
    first at 10 bits in both.

    With ``block_mode`` free codes start at 257 and the header says so. The same
    widening rule then pads nothing, since a width now spans 256 codes, a whole number
    of groups of eight. ``clear_every`` writes a CLEAR after that many codes, padded to
    the end of its group like ncompress's. Without CLEARs, on 9 000-byte inputs, its
    output matched a build of ncompress commit ``3303f31`` (which reports itself as 5.1)
    byte for byte at 9, 10, 12 and 16 bits.

    ``table_limit`` is the last free code the table may take, ``2 ** max_bits - 1`` by
    default. ncompress 5.0's ``-b9`` bug is ``table_limit=512``: a code that does not
    fit in 9 bits, written anyway.

    ``nine_bit_widens`` writes a 9-bit stream the way compress 4.0 (1985) does: once the
    table is full, the code after the one written with the table full starts a padded
    10-bit era, though no value reaches 512. Its output matched a build of compress 4.0
    (ncompress repository commit ``6235344``) byte for byte at ``-b9`` on inputs short
    enough that compress 4.0 writes no CLEAR.
    """
    out = bytearray(b"\x1f\x9d" + bytes([max_bits | (0x80 if block_mode else 0)]))
    width, in_group, bits, nbits = 9, 0, 0, 0
    first_free = 257 if block_mode else 256
    free_code = first_free
    last_free = (1 << max_bits) - 1 if table_limit is None else table_limit
    table = {bytes([i]): i for i in range(256)}
    codes = 0
    codes_with_full_table = 0

    def put(code: int) -> None:
        nonlocal bits, nbits, in_group
        bits |= code << nbits
        nbits += width
        in_group = (in_group + 1) % 8
        while nbits >= 8:
            out.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8

    def emit(code: int) -> None:
        nonlocal width, codes, codes_with_full_table
        widen = free_code > 1 << width and width < max_bits
        if nine_bit_widens and width == max_bits == 9 and free_code > last_free:
            codes_with_full_table += 1
            widen = codes_with_full_table == 2
        if widen:
            while in_group:
                put(0)
            width += 1
        put(code)
        codes += 1

    prefix = b""
    for byte in data:
        extended = prefix + bytes([byte])
        if extended in table:
            prefix = extended
            continue
        emit(table[prefix])
        if free_code <= last_free:
            table[extended] = free_code
            free_code += 1
        prefix = bytes([byte])
        if clear_every and codes % clear_every == 0:
            emit(256)
            while in_group:
                put(0)
            width = 9
            free_code = first_free
            codes_with_full_table = 0
            table = {bytes([i]): i for i in range(256)}
    if prefix:
        emit(table[prefix])
    if nbits:
        out.append(bits & 0xFF)
    return bytes(out)
