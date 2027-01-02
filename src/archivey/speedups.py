"""The interfaces of the speedups a format or codec plugin can ask archivey for.

**Experimental**, as :mod:`archivey.formats` is: any release may change it.

archivey-speedups, archivey's optional Rust package, has fast versions of some decoders.
A plugin asks for one by name with :meth:`archivey.formats.ReaderContext.speedup` or
:meth:`archivey.formats.CodecCall.speedup`. The call returns the speedup when it can
run: the package is installed, recent enough, and allowed by the caller's library
policy, and, for a decoder under ``ProcessIsolation.NATIVE_DECODERS``, a decoder child
can run it. ``"crc16_arc"`` and ``"crc32c"`` are checksums, and checksums run in this
process under every isolation setting. Otherwise it returns ``None``, and the plugin
uses a Python decoder of its own with the same interface::

    make = context.speedup("lzw") or my_lzw.Decompressor

Under ``NATIVE_DECODERS``, the first ``speedup()`` call in a process may start a
decoder child, to learn what the package can run. Making a decoder then takes a decoder
child of its own. A block decoder takes one at its first block, and another when it
needs one: after a refused block, in a second thread at the same time, or after
``fork``. Each of these calls raises ``ResourceUnavailableError`` if no child can start.

A speedup gives the same bytes and raises the same errors as a correct Python decoder
of the same interface: the choice changes speed only. A speedup's own fault (a Rust
panic) raises ``CorruptionError``. archivey gives back the decoder child of every
object it handed out when the reader closes (for ``ReaderContext.speedup``) or when
the member stream closes (for ``CodecCall.speedup``). A reader that makes an LZW or
LZX decompressor per member closes each one when the member is done, so it does not
hold a decoder child per member until it closes.
"""

from __future__ import annotations

from typing import Literal, Protocol, overload

__all__ = [
    "BlockDecompress",
    "BrotliDecompressor",
    "BrotliFactory",
    "Crc16",
    "Crc32c",
    "LzhDecompressor",
    "LzhFactory",
    "LzwDecompressor",
    "LzwFactory",
    "LzxDecompressor",
    "LzxFactory",
    "SpeedupName",
    "ZipLegacyDecompressor",
    "ZipLegacyFactory",
]

SpeedupName = Literal[
    "adc",
    "brotli",
    "crc16_arc",
    "crc32c",
    "lzfse",
    "lzh",
    "lzo1x",
    "lzvn",
    "lzw",
    "lzx",
    "snappy",
    "zip_legacy",
]
"""The speedups a plugin can ask for, and what each one returns:

- ``"adc"``: :class:`BlockDecompress`, Apple Data Compression (old DMG images).
- ``"brotli"``: :class:`BrotliFactory`, Brotli (``.br``, 7z's Brotli).
- ``"crc16_arc"``: :class:`Crc16`, CRC-16/ARC (LHA).
- ``"crc32c"``: :class:`Crc32c`, CRC-32C (Snappy's ``.sz`` chunks).
- ``"lzfse"``, ``"lzvn"``: :class:`BlockDecompress`, Apple's LZFSE and raw LZVN (DMG).
- ``"lzh"``: :class:`LzhFactory`, every compressed LHA, ARJ and Zoo method archivey
  reads (LHA's ``-lh1-``, ``-lh4-`` to ``-lh7-``, ``-lhx-``, ``-lk7-``, ``-lzs-``,
  ``-lz5-``; ARJ's methods 1 to 4; Zoo's LZW, and its LZH, which is ``-lh5-``); stored
  members (``-lh0-``, ``-lz4-``, ``-pm0-``, ARJ method 0) need no decoder.
- ``"lzo1x"``: :class:`BlockDecompress`, one LZO1X block (lzop, SquashFS).
- ``"lzw"``: :class:`LzwFactory`, Unix ``compress`` (``.Z``).
- ``"lzx"``: :class:`LzxFactory`, Microsoft LZX (CAB).
- ``"snappy"``: :class:`BlockDecompress`, one raw Snappy block, which declares its own
  size; the ``.sz`` framing is not part of it.
- ``"zip_legacy"``: :class:`ZipLegacyFactory`, ZIP's DOS-era methods: Shrink,
  Reduce, Implode and DCL Implode.
"""


class Crc16(Protocol):
    """``crc16_arc(data, value=0)``: the CRC-16/ARC of ``data``, going on from
    ``value``."""

    def __call__(
        self, data: bytes | bytearray | memoryview, value: int = 0, /
    ) -> int: ...


class Crc32c(Protocol):
    """``crc32c(data, value=0)``: the CRC-32C (Castagnoli) of ``data``, going on from
    ``value``, as ``zlib.crc32`` does."""

    def __call__(
        self, data: bytes | bytearray | memoryview, value: int = 0, /
    ) -> int: ...


class BlockDecompress(Protocol):
    """Decode one whole block. Pass exactly one of ``out_size=``, the block's exact
    decoded size, and ``max_size=``, the most it may decode to."""

    @overload
    def __call__(
        self, block: bytes | bytearray | memoryview, /, *, out_size: int
    ) -> bytes: ...

    @overload
    def __call__(
        self, block: bytes | bytearray | memoryview, /, *, max_size: int
    ) -> bytes: ...

    def __call__(
        self,
        block: bytes | bytearray | memoryview,
        /,
        *,
        out_size: int | None = None,
        max_size: int | None = None,
    ) -> bytes: ...


class BrotliDecompressor(Protocol):
    """One Brotli stream, with the interface of ``lzma.LZMADecompressor``.

    The stream marks its own end: ``eof`` is set there, and the bytes after it are
    ``unused_data``. A stream that ends early raises nothing, and ``eof`` stays false.
    An error raises once the output decoded before it is handed out, and again from
    every later call. How much output that is can depend on how the input was split.
    Raises ``ResourceUnavailableError`` when the window, at most 16 MiB, cannot be
    allocated.
    """

    def decompress(
        self, data: bytes | bytearray | memoryview, max_length: int = -1
    ) -> bytes: ...

    def close(self) -> None:
        """Give back the decoder child this object runs in, if any; in this process it
        does nothing. Close it when the member it decodes is done: archivey closes what
        is still open when the reader or the stream closes. Closing twice is
        harmless; a closed object in a decoder child raises ``ArchiveyUsageError``."""
        ...

    @property
    def eof(self) -> bool: ...

    @property
    def unused_data(self) -> bytes: ...

    @property
    def needs_input(self) -> bool: ...


class BrotliFactory(Protocol):
    """``Decompressor()``."""

    def __call__(self) -> BrotliDecompressor: ...


class LzhDecompressor(Protocol):
    """One LHA, ARJ or Zoo member, with the interface of ``lzma.LZMADecompressor`` plus
    ``flush()``, which marks the end of the input and returns the rest of the output.

    Before ``flush()``, a call decodes only as far as the input given surely goes: a
    command starts only with as much input at hand as its method's longest command reads
    (9 bytes for the static-Huffman methods, 42 for ``-lh1-``), and a static-Huffman
    block header with 2 KiB. After it, the stream reads as zero bytes past its end, and
    a decode that used them raises ``TruncatedError``. Decoding stops at the member's
    size, and input after it is ignored (:attr:`ends_clean` tells whether there was
    any). ``max_length`` bounds what each call returns, ``flush()`` included, and how
    far it decodes. A decode error raises from the call that finds it and from every
    later call.

    ``"zoo_lzw"`` differs, because its data has an end code. Decoding stops there, and
    output past the member's size raises ``CorruptionError``. A code starts only with
    all its bits at hand, and data that ends before the end code raises
    ``TruncatedError``. An error raises once the output decoded before it is returned.
    """

    def decompress(
        self, data: bytes | bytearray | memoryview, max_length: int = -1
    ) -> bytes: ...

    def flush(self, max_length: int = -1) -> bytes: ...

    def close(self) -> None:
        """Give back the decoder child this object runs in, if any; in this process it
        does nothing. Close it when the member it decodes is done: archivey closes what
        is still open when the reader or the stream closes. Closing twice is
        harmless. In a decoder child, ``decompress`` and ``flush`` on a closed object
        raise ``ArchiveyUsageError``; its properties keep their values from before."""
        ...

    @property
    def eof(self) -> bool:
        """All the member's bytes are decoded and returned."""
        ...

    @property
    def needs_input(self) -> bool: ...

    @property
    def ends_clean(self) -> bool:
        """At :attr:`eof`, whether the data ended with the member: nothing decoded past
        its size, and only zero bits are left of the input given. A format that allows
        nothing else after a member checks this, and then the input it has not given.
        ``False`` before :attr:`eof`."""
        ...


class LzhFactory(Protocol):
    """``Decompressor(method, size)``: ``method`` is the LHA method name (``"-lh1-"``,
    ``"-lh4-"`` to ``"-lh7-"``, ``"-lhx-"``, ``"-lk7-"``, ``"-lzs-"``, ``"-lz5-"``),
    ``"arj"`` for ARJ's methods 1 to 3, ``"arj4"`` for its method 4 or ``"zoo_lzw"`` for
    Zoo's LZW, and ``size`` the member's decoded size. Another name raises
    ``ValueError``."""

    def __call__(self, method: str, size: int, /) -> LzhDecompressor: ...


class LzwDecompressor(Protocol):
    """One Unix ``compress`` stream, with the interface of ``lzma.LZMADecompressor``
    plus ``flush()``, which marks the end of the input and returns the rest of the
    output. ``max_length`` bounds what each call returns, ``flush()`` included. A bad
    code after some output returns the bytes decoded before it, and the error raises
    from the next call.

    A decompressor made with a stream's :attr:`header_params` and
    :attr:`nine_bit_widens` decodes from any of the :attr:`clear_offsets` a decode of
    that stream reported.
    """

    def decompress(
        self, data: bytes | bytearray | memoryview, max_length: int = -1
    ) -> bytes: ...

    def flush(self, max_length: int = -1) -> bytes: ...

    def close(self) -> None:
        """Give back the decoder child this object runs in, if any; in this process it
        does nothing. Close it when the member it decodes is done: archivey closes what
        is still open when the reader or the stream closes. Closing twice is
        harmless. In a decoder child, ``decompress`` and ``flush`` on a closed object
        raise ``ArchiveyUsageError``; its properties keep their values from before."""
        ...

    @property
    def eof(self) -> bool: ...

    @property
    def needs_input(self) -> bool: ...

    @property
    def unused_data(self) -> bytes: ...

    @property
    def truncation(self) -> str | None:
        """After ``flush()``, what showed that the stream was cut short, else
        ``None``."""
        ...

    @property
    def header_params(self) -> tuple[int, bool] | None:
        """The header's maximum code width and block mode, once read (or as
        given)."""
        ...

    @property
    def nine_bit_widens(self) -> bool | None:
        """The layout a full 9-bit table takes, once the decode has found it (or as
        given)."""
        ...

    @property
    def clear_offsets(self) -> list[tuple[int, int]]:
        """The CLEAR codes the last call passed, as (input offset, output offset)
        pairs counted as :attr:`total_in` and :attr:`total_out` count."""
        ...

    @property
    def total_in(self) -> int: ...

    @property
    def total_out(self) -> int: ...


class LzwFactory(Protocol):
    """``Decompressor(*, max_width=None, block_mode=None, nine_bit_widens=None)``.
    ``max_width`` and ``block_mode`` (both or neither) describe a stream without its
    3-byte header; with neither, the decompressor reads the header.
    ``nine_bit_widens`` fixes the layout a full 9-bit table takes (``None``: probe
    the stream)."""

    def __call__(
        self,
        *,
        max_width: int | None = None,
        block_mode: bool | None = None,
        nine_bit_widens: bool | None = None,
    ) -> LzwDecompressor: ...


class LzxDecompressor(Protocol):
    """One LZX stream (a CAB folder), with the interface of ``lzma.LZMADecompressor``
    plus ``flush()`` and ``set_output_size()``. The stream ends at its output size, so
    it has no ``unused_data``."""

    def set_output_size(self, output_size: int, /) -> None: ...

    def decompress(
        self, data: bytes | bytearray | memoryview, max_length: int = -1
    ) -> bytes: ...

    def flush(self, max_length: int = -1) -> bytes: ...

    def close(self) -> None:
        """Give back the decoder child this object runs in, if any; in this process it
        does nothing. Close it when the member it decodes is done: archivey closes what
        is still open when the reader or the stream closes. Closing twice is
        harmless. In a decoder child, ``decompress`` and ``flush`` on a closed object
        raise ``ArchiveyUsageError``; its properties keep their values from before."""
        ...

    @property
    def eof(self) -> bool: ...

    @property
    def needs_input(self) -> bool: ...

    @property
    def output_size(self) -> int | None: ...

    @property
    def total_out(self) -> int: ...


class LzxFactory(Protocol):
    """``Decompressor(window_bits, *, output_size=None)``."""

    def __call__(
        self, window_bits: int, *, output_size: int | None = None
    ) -> LzxDecompressor: ...


class ZipLegacyDecompressor(Protocol):
    """One member of a DOS-era ZIP method, with the
    :class:`archivey.formats.Decompressor` interface and its ``end_input()``: Shrink,
    Reduce and Implode have no end marker.

    A call decodes as far as the input given goes, and keeps the symbol it could not
    finish for the next call; ``max_length`` stops it after the first symbol that
    fills it. A corrupt symbol after some output raises once that output is handed
    out, and again from every later call. ``end_input()`` raises ``TruncatedError``
    when the stream cannot end where the input did. Bytes after the end are
    ``unused_data``.
    """

    def decompress(
        self, data: bytes | bytearray | memoryview, max_length: int = -1
    ) -> bytes: ...

    def end_input(self) -> None: ...

    def close(self) -> None:
        """Give back the decoder child this object runs in, if any; in this process it
        does nothing. Close it when the member it decodes is done: archivey closes what
        is still open when the reader or the stream closes. Closing twice is
        harmless; a closed object in a decoder child raises ``ArchiveyUsageError``."""
        ...

    @property
    def eof(self) -> bool: ...

    @property
    def unused_data(self) -> bytes: ...

    @property
    def needs_input(self) -> bool: ...


class ZipLegacyFactory(Protocol):
    """``Decompressor(method, size, flags=0)``: ``method`` is the ZIP method number (1
    Shrink, 2 to 5 Reduce, 6 Implode, 10 DCL Implode), ``size`` the member's decoded
    size (``None`` when unknown; Reduce and Implode need it), and ``flags`` its
    general-purpose flags, of which Implode reads bits 1 (an 8 KiB window) and 2 (a
    literal tree). Another method, a size below 0, flags below 0 or past 16 bits, or a
    missing size raises ``ValueError``; an argument that is not an int raises
    ``TypeError``."""

    def __call__(
        self, method: int, size: int | None, flags: int = 0, /
    ) -> ZipLegacyDecompressor: ...
