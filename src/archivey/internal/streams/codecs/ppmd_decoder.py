"""The PPMd decoder over pyppmd (1.3.3 and later: ``deps.PYPPMD_MINIMUM``)."""

from __future__ import annotations

import os
from typing import BinaryIO, Protocol

from archivey.exceptions import (
    CorruptionError,
    ResourceUnavailableError,
    TruncatedError,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.overrides import override
from archivey.internal.streams.decompressor_stream import (
    BaseDecoder,
    DecodeOut,
    DecompressorStream,
    SeekPoint,
)

# Per-call output request for PPMd8 decodes without a declared size; 64 KiB matches
# the stream layer's read chunk. pyppmd's ``-1`` asks for all the output at once, so
# the bound keeps one call's output, and on corrupt data its fill, to one chunk.
# PPMd8's end mark stops the decode on valid data; PPMd7 has none, which is why
# PpmdDecoder refuses to decode it without ``unpack_size``.
_PPMD_UNSIZED_DECODE_CHUNK = 65536

# pyppmd parses ``decode``'s ``length`` as a C ``int``; anything larger raises a bare
# ``OverflowError``. A request is capped here and the rest is asked for on the next
# call. The oversized request comes from ``feed(chunk, -1)`` — what ``readall()`` /
# ``read(-1)`` sends — whose limit is the whole remaining ``unpack_size``, and from
# one large ``read(n)``; either reaches it on a member over 2 GiB, or on a header
# that overstates ``unpack_size`` past that.
_PPMD_MAX_REQUEST = (1 << 31) - 1

# Input after a member's declared output that a ``refuse_input_after_end`` decoder
# collects before its end check: room for an end mark and its range-coder flush.
# Measured on pyppmd 1.3.1 and 7-Zip 23.01, that is at most 3 bytes for PPMd8 and 1
# for PPMd7; the bound leaves slack over it, so that a producer that flushes a little
# more reaches the end check rather than being refused for its length. More is input
# the member does not use (see ``PpmdDecoder._check_end``).
_PPMD_TAIL_MAX = 16

# The five bytes 7-Zip's PPMd7 range coder writes for a stream with no symbols.
_PPMD7_EMPTY_STREAM = b"\x00" * 5

# Output asked of pyppmd per call at compressed EOF (a truncated member, or a password
# check's capped input): the stream drains the rest through further calls rather than
# taking it all from ``flush``.
_PPMD_FLUSH_DRAIN_CHUNK = 65536


def model_allocation_message(mem_size: int) -> str:
    """The error for a model that cannot be allocated."""
    return (
        "The PPMd decoder could not allocate this member's model "
        f"(mem_size={mem_size} bytes). A memory limit on this process (a container "
        "limit, RLIMIT_AS) is the likely cause. Run with more memory, or lower "
        "DecoderLimits.max_decoder_memory to refuse such members up front."
    )


def _request_size(max_length: int) -> int:
    """The output one native ``decode`` asks for, given the caller's ``max_length``.

    ``-1`` (unsized) becomes one bounded chunk, never pyppmd's ``-1``.
    """
    if max_length < 0:
        return _PPMD_UNSIZED_DECODE_CHUNK
    return min(max_length, _PPMD_MAX_REQUEST)


class _PpmdNativeDecoder(Protocol):
    """The ``pyppmd.Ppmd7Decoder`` / ``Ppmd8Decoder`` methods this adapter calls.

    ``length`` is the library's keyword. ``needs_input`` is read via ``getattr``
    as defensive coverage; the pinned floor (``pyppmd>=1.3.3``) exposes it on
    both decoders, and no known build lacks it.
    """

    def decode(self, data: bytearray | bytes | memoryview, length: int) -> bytes: ...

    @property
    def eof(self) -> bool: ...


class PpmdDecoder(BaseDecoder):
    """Decode a PPMd stream via ``pyppmd``.

    Variant 7 (``Ppmd7Decoder``) is the 7z var.H coder. Variant 8 (``Ppmd8Decoder``)
    is ZIP method 98 / WinZip ZIPX PPMd, which also carries a restore-method parameter.

    ``unpack_size`` (the 7z folder / ZIP member size) is passed through as
    ``max_length`` on every ``decode`` call, matching py7zr's
    ``PpmdDecompressor.decompress(..., max_length)``. A container that overstates
    ``unpack_size`` cannot be detected before decoding; the member then ends short of
    it at compressed EOF, which is ``TruncatedError``.

    Because PPMd7 has no end mark, there is no safe request size without knowing the
    payload length — so ``unpack_size`` is **required** for variant 7 (the 7z header
    always provides it). PPMd8 carries an end mark that stops the native worker on
    valid data, so variant 8 may be unsized; it is then decoded via bounded
    :data:`_PPMD_UNSIZED_DECODE_CHUNK` requests in a drain loop, never ``-1``.

    ``pack_size`` is the container-declared compressed length (7z pack stream / ZIP
    compressed size, or the sized view length). It says when the whole member is
    here, and it is **required for PPMd7** (see ``__init__``): its end check holds back
    the pack's last byte (:attr:`_withheld`). ``PpmdCodec`` fills it from the sized
    source (``compressed_input_size``) or, for chained 7z folders whose PPMd input is
    unsized (AES), from the plumbed coder input size. PPMd8 may leave it unknown. No
    input is ever made up: a member whose input ends before its output does is
    ``TruncatedError``, and unsized PPMd8 ends at its end mark.

    ``refuse_input_after_end`` (``StreamConfig.refuse_input_after_end``: a ZIP member,
    a 7z coder) checks that the member's input ends where its declared output does, as
    7-Zip does (:meth:`_check_end`); a byte it leaves is ``DataAfterEndError`` through
    the stream.

    **Invariant:** ``pack_size`` must measure the same byte stream that
    ``feed()`` accumulates into ``_fed_compressed`` (the PPMd coder's compressed
    input — after ZIP method-98 header stripping / as the 7z pack ``SlicingStream``
    length). If a wrapper sets ``compressed_input_size`` to a larger enclosing
    member while feeding only a subset, the decoder would never see the pack
    complete, and would withhold no byte.
    """

    def __init__(
        self,
        *,
        order: int,
        mem_size: int,
        variant: int = 7,
        restore_method: int = 0,
        unpack_size: int | None = None,
        pack_size: int | None = None,
        refuse_input_after_end: bool = False,
    ) -> None:
        if variant != 8 and unpack_size is None:
            raise ValueError(
                "PPMd7 (7z var.H) requires unpack_size: the format has no end mark, "
                "so only the declared size says where the output stops"
            )
        if variant != 8 and pack_size is None:
            # The end check (``_check_end``) holds back the pack's last byte, so it
            # needs to know which byte that is. PPMd7 is 7z-only and 7z always knows
            # the pack length (sized pack slice, or the preceding coder's output for
            # AES folders).
            raise ValueError(
                "PPMd7 (7z var.H) requires pack_size: it has no end mark, so the check "
                "that its input ends where its output does needs the declared "
                "compressed length"
            )
        self._order = order
        self._mem_size = mem_size
        self._variant = variant
        self._restore_method = restore_method
        self._unpack_size = unpack_size
        self._pack_size = pack_size
        self._produced = 0
        self._fed_compressed = 0
        self._compressed_eof = False
        # Set by ``flush`` while output may still follow: the stream keeps pulling it
        # through ``feed(b"")`` until this decoder has none left
        # (``drains_after_flush``), then calls ``flush`` again.
        self._draining = False
        # Set when the member's model could not be allocated: every later ``feed`` and
        # ``flush`` raises ``ResourceUnavailableError`` again, since there is no decoder
        # to go on with.
        self._refusal: str | None = None
        self._decomp: _PpmdNativeDecoder | None = None
        self._refuse_input_after_end = refuse_input_after_end
        # Input fed after the output reached ``unpack_size``, before the end check
        # (``_check_end``), and whether that check has run.
        self._tail = b""
        self._end_checked = False
        # PPMd7: the pack's last byte, held back from pyppmd until it asks for more
        # input. A 7z PPMd7 stream uses every byte of its input (see ``_check_end``), so
        # a decode that reaches the declared output without it leaves input unused.
        # pyppmd sets a PPMd7 ``eof`` only at an end mark (from 1.3.2,
        # GHSA-rhhf-rggw-xcx8), which a 7z stream does not have, so this is the only
        # sign of that. ``_withholding`` says this decoder does it, and ``_withheld``
        # is the byte while it is held.
        self._withholding = variant == 7
        self._withheld = b""

    def _open_native(self) -> None:
        """Create the decoder ``_decomp``, unless it is there.

        ``mem_size`` is bounded one layer up, by ``check_decoder_memory`` in
        ``codecs/ppmd_codec.py``, against ``DecoderLimits.max_decoder_memory``: these
        constructor calls are the allocation, and a ``mem_size`` admitted here is memory
        this process pays. Two paths reach this class without passing that guard: a
        direct ``PpmdDecompressorStream`` in the tests, and ``recreate()`` rebuilding
        from a ``mem_size`` the guard already passed. Anything new that constructs a
        decoder from an archive-declared number calls the guard first.
        """
        if self._decomp is not None:
            return
        if self._refusal is not None:
            raise ResourceUnavailableError(self._refusal)
        import pyppmd

        try:
            if self._variant == 8:
                self._decomp = pyppmd.Ppmd8Decoder(
                    self._order, self._mem_size, self._restore_method
                )
            else:
                self._decomp = pyppmd.Ppmd7Decoder(self._order, self._mem_size)
        except MemoryError as exc:
            # The constructor allocates the model, and nothing else here allocates much.
            self._refusal = model_allocation_message(self._mem_size)
            raise ResourceUnavailableError(self._refusal) from exc

    def recreate(self, point: SeekPoint, inner: BinaryIO) -> PpmdDecoder:
        del point, inner
        return PpmdDecoder(
            order=self._order,
            mem_size=self._mem_size,
            variant=self._variant,
            restore_method=self._restore_method,
            unpack_size=self._unpack_size,
            pack_size=self._pack_size,
            refuse_input_after_end=self._refuse_input_after_end,
        )

    @property
    def _native(self) -> _PpmdNativeDecoder:
        """The decoder, once the first input has come (never before)."""
        assert self._decomp is not None
        return self._decomp

    def _max_length(self) -> int:
        if self._unpack_size is None:
            return -1
        return max(0, self._unpack_size - self._produced)

    def _pack_complete(self) -> bool | None:
        """True if declared pack fully fed, False if known short, None if unknown."""
        if self._pack_size is None:
            return None
        return self._fed_compressed >= self._pack_size

    def _decode(self, data: bytes, max_length: int) -> bytes:
        if max_length == 0:
            return b""
        # Decoding after native EOF is trailing garbage at best; drop the input.
        if self._native.eof and max_length < 0:
            return b""
        if (
            not data
            and getattr(self._native, "needs_input", False)
            and not self._native.eof
        ):
            if not self._withheld:
                # pyppmd needs input that is not here: wait for it, or, at compressed
                # EOF, the member is truncated. No input is made up.
                return b""
            # pyppmd needs the pack's last byte: hand it over.
            data, self._withheld = self._withheld, b""
        # Unsized PPMd8 (PPMd7 without a size is rejected in __init__) asks for one
        # bounded chunk per call, never pyppmd's ``-1``: the stream asks again while
        # ``needs_input`` is False. Valid PPMd8 stops at its end mark.
        return self._native.decode(data, _request_size(max_length))

    def feed(self, chunk: bytes, max_length: int = -1) -> DecodeOut:
        self._open_native()
        if chunk:
            self._fed_compressed += len(chunk)
        if (
            self._withholding
            and chunk
            and self._pack_size is not None
            and self._fed_compressed - len(chunk)
            < self._pack_size
            <= self._fed_compressed
        ):
            # The chunk that completes the pack: keep its last byte back.
            self._withheld = chunk[-1:]
            chunk = chunk[:-1]
        if self._at_declared_size():
            return self._feed_after_size(chunk)
        # Honour both the container unpack_size cap and the stream-layer read budget.
        unpack_cap = self._max_length()
        if max_length >= 0 and unpack_cap >= 0:
            limit = min(max_length, unpack_cap)
        elif max_length >= 0:
            limit = max_length
        else:
            limit = unpack_cap
        if self._compressed_eof:
            # After compressed EOF: the same bounded request as ``flush``'s, never the
            # whole declared remainder, whether or not the drain is still running.
            limit = (
                _PPMD_FLUSH_DRAIN_CHUNK
                if limit < 0
                else min(limit, _PPMD_FLUSH_DRAIN_CHUNK)
            )
        if not chunk and self._native.eof:
            # pyppmd sets ``eof`` at the end mark only: nothing follows it.
            return DecodeOut(b"")
        out = self._decode(chunk, limit)
        self._produced += len(out)
        if self._draining and len(out) < limit:
            # All input is in, so a short return is the end: ask pyppmd nothing more
            # on the drain; the stream's next ``flush`` settles the member.
            self._draining = False
        self._maybe_check_end()
        return DecodeOut(out)

    def _at_declared_size(self) -> bool:
        """Whether a ``refuse_input_after_end`` member has all its output."""
        return (
            self._refuse_input_after_end
            and self._unpack_size is not None
            and self._decomp is not None
            and self._produced >= self._unpack_size
        )

    def _feed_after_size(self, chunk: bytes) -> DecodeOut:
        """Take input fed after the declared output: an end mark, or surplus."""
        if chunk:
            if self._end_checked:
                self._input_after_end = True
                return DecodeOut(b"")
            self._tail += chunk
            if len(self._tail) > _PPMD_TAIL_MAX:
                self._end_checked = True
                self._input_after_end = True
                return DecodeOut(b"")
        self._maybe_check_end()
        return DecodeOut(b"")

    def _maybe_check_end(self) -> None:
        """Run the end check once the output is complete and all input is in."""
        if (
            self._end_checked
            or not self._at_declared_size()
            or not (self._compressed_eof or self._pack_complete() is True)
        ):
            return
        self._end_checked = True
        if not self._check_end():
            self._input_after_end = True

    def _check_end(self) -> bool:
        """Whether the input ends where the declared output does, as 7-Zip checks.

        The input given to pyppmd past the last symbol is ``unused_data``, and the input
        fed after the output was complete is :attr:`_tail`. A PPMd7 stream (7z) has no
        end mark: it ends where its range coder's code is zero, and every byte of its
        input is used by then (7-Zip's range decoder, which pyppmd runs, reads ahead
        eagerly). pyppmd exposes neither the code nor, without an end mark, ``eof`` or
        ``unused_data``, so the check is that the held-back last byte (``_withheld``)
        was needed; that is weaker than 7-Zip's (see the comment below). A PPMd8 stream
        (ZIP) ends with an end mark, which one more one-symbol decode reaches without
        output; 7-Zip refuses a member without one. A member that declares no output has
        the empty stream's bytes, or nothing, as its whole input.
        """
        native = self._native
        if self._variant != 8:
            if self._produced == 0:
                return self._tail + self._withheld in (b"", _PPMD7_EMPTY_STREAM)
            # pyppmd never sets ``eof`` here (no end mark), and does not expose the
            # range code. Output complete with the last byte still held back is input
            # left over. The converse does not hold: the range decoder reads its last
            # byte while it decodes some symbol k, and the symbols after k need no
            # input, so a declared size cut after k reads clean here (the 7z CRC still
            # catches it; dev-docs/known-issues.md).
            return not self._withheld and not self._tail
        if not native.eof:
            out = native.decode(self._tail, 1)
            self._tail = b""
            if out:
                return False
            if not native.eof:
                # No end mark: pyppmd waits for input that is not coming.
                self._pending_error = CorruptionError(
                    "PPMd8 stream has no end mark after its declared size"
                )
                return True
        return not _unused(native) and not self._tail

    def flush(self) -> DecodeOut:
        self._open_native()
        # The only input still to give pyppmd is PPMd7's withheld last byte; nothing is
        # made up. Output after it comes in bounded chunks, which the stream drains.
        self._compressed_eof = True
        self._draining = False
        max_length = self._max_length()
        out = b""
        if max_length != 0 and self._withheld:
            limit = (
                _PPMD_FLUSH_DRAIN_CHUNK
                if max_length < 0
                else min(max_length, _PPMD_FLUSH_DRAIN_CHUNK)
            )
            out = self._decode(b"", limit)
            self._produced += len(out)
            if len(out) == limit and not self.finished:
                self._draining = True
                return DecodeOut(out)
        if not self.finished:
            self._pending_error = TruncatedError("File is truncated")
        self._maybe_check_end()
        return DecodeOut(out)

    @property
    @override
    def drains_after_flush(self) -> bool:
        """True while output may still follow a ``flush``."""
        return self._draining and not self.finished

    @property
    def finished(self) -> bool:
        # Prefer the container size when known: it detects truncation (short output
        # at compressed EOF) and ends the member exactly at its boundary — PPMd7 has
        # no end mark, so native eof alone cannot do either.
        if self._unpack_size is not None:
            return self._produced >= self._unpack_size
        return self._decomp is not None and bool(self._decomp.eof)

    @property
    @override
    def needs_input(self) -> bool:
        if self._decomp is None:
            return True
        return bool(getattr(self._decomp, "needs_input", True))


def PpmdDecompressorStream(
    path: str | os.PathLike[str] | BinaryIO,
    *,
    order: int,
    mem_size: int,
    variant: int = 7,
    restore_method: int = 0,
    unpack_size: int | None = None,
    pack_size: int | None = None,
    refuse_input_after_end: bool = False,
    collector: DiagnosticCollector | None = None,
) -> DecompressorStream:
    """Decode a PPMd stream (forward-only).

    ``variant=7`` is 7z PPMd var.H; ``variant=8`` is ZIP method 98 (PPMd8).
    ``unpack_size`` and ``pack_size`` are required for PPMd7 (no end mark — see
    :class:`PpmdDecoder`). ``pack_size`` is the container-declared compressed length
    (or sized view). For PPMd8, ``unpack_size`` / ``pack_size`` are recommended when
    the container declares them; unsized PPMd8 relies on the end mark.
    """
    return DecompressorStream(
        path,
        make_decoder=lambda _p, _i: PpmdDecoder(
            order=order,
            mem_size=mem_size,
            variant=variant,
            restore_method=restore_method,
            unpack_size=unpack_size,
            pack_size=pack_size,
            refuse_input_after_end=refuse_input_after_end,
        ),
        collector=collector,
        codec_name="ppmd",
        refuse_input_after_end=refuse_input_after_end,
    )


def _unused(native: _PpmdNativeDecoder) -> bytes:
    """pyppmd's input left after the stream's end (only meaningful at ``eof``)."""
    return bytes(getattr(native, "unused_data", b"") or b"")
