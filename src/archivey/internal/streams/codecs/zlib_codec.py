"""zlib and raw DEFLATE: the codecs, and the checks they add around rapidgzip (the
Adler-32 check, the format gate on the first bytes).
"""

from __future__ import annotations

import io
import zlib
from collections.abc import Callable
from contextlib import suppress
from typing import BinaryIO

from archivey.config import DecoderLimits, ProcessIsolation
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    exception_detail,
)
from archivey.internal.caller_stop import (
    CallerStop,
    from_callers_source,
    is_interrupt,
    lost_bytes_on_interrupt,
)
from archivey.internal.config import StreamConfig
from archivey.internal.overrides import override
from archivey.internal.probe_verdict import ProbeVerdict, probe_verdict
from archivey.internal.streams.codecs.base import (
    BZIP2_HEADER,
    GZIP_MAGIC,
    RAW_DEFLATE_WBITS,
    Codec,
    CodecParams,
    CodecSource,
    ProbeChargeDecode,
    ProbeReadAt,
    _restoring_position,
    _source_tail,
    _stream_prefix,
)
from archivey.internal.streams.codecs.deflate_decoder import ZlibDecompressorStream
from archivey.internal.streams.codecs.deflate_family_codec import _DeflateFamilyCodec
from archivey.internal.streams.codecs.deflate_resume import stream_end
from archivey.internal.streams.codecs.isolated import IN_PROCESS, Natives
from archivey.internal.streams.codecs.stdlib_takeover import (
    _DRAIN_CHUNK,
    _drain_into,
    _EndCheckStream,
    _OutputChecksum,
    _seek_reached_end,
    _SourceViews,
    _StdlibOnAcceleratorError,
)
from archivey.internal.streams.decompressor_stream import (
    DataAfterEndError,
    StreamChecksumError,
    input_after_end_error,
    release_decoder,
    zlib_error,
)
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.resume import ask_resume_offset
from archivey.internal.streams.streamtools.binaryio import decode_to
from archivey.types import StreamFormat


def _rapidgzip_may_read_as_another_format(source: CodecSource) -> bool:
    """Whether rapidgzip may take raw DEFLATE ``source`` for gzip, zlib or bzip2.

    rapidgzip 0.16 is told no format: it looks at the first bytes and tries gzip, zlib,
    bzip2 and then raw DEFLATE (``determineFileTypeAndOffset``), so a raw DEFLATE source
    that starts like one of the others is decoded as that format, where the standard
    library raises at the first block. The test is wider than rapidgzip's own: every
    header it takes for zlib passes :func:`_zlib_header_plausible`, every gzip one
    starts ``1f 8b``, and every bzip2 one is ``BZh`` and a digit from 1 to 9.
    """
    prefix = _stream_prefix(source, 4)
    return (
        prefix.startswith(GZIP_MAGIC)
        or _zlib_header_plausible(prefix[:2])
        or BZIP2_HEADER.match(prefix) is not None
    )


def _rapidgzip_reads_as_zlib(source: CodecSource) -> bool:
    """Whether rapidgzip takes zlib ``source`` for a zlib stream.

    Its zlib header check is :func:`_zlib_header_plausible` without a preset
    dictionary (``FDICT``): a header with one is not zlib to rapidgzip, which then
    decodes the source as raw DEFLATE from its first byte. The standard library reads
    the header and raises for the missing dictionary.
    """
    prefix = _stream_prefix(source, 2)
    return _zlib_header_plausible(prefix) and not prefix[1] & 0x20


def _stdlib_zlib(
    source: CodecSource, config: StreamConfig, *, wbits: int = zlib.MAX_WBITS
) -> BinaryIO:
    return ZlibDecompressorStream(
        source,
        wbits=wbits,
        collector=config.collector,
        report_trailing_data=config.report_trailing_data,
        refuse_input_after_end=config.refuse_input_after_end,
        index=config.records_restart_points,
        file_index=config.seekable,
        natives=config.natives,
        source_origin=config.source_origin,
    )


def _zlib_adler_trailer(source: CodecSource) -> int | None:
    """The last four bytes of a zlib ``source`` as its Adler-32 trailer, or ``None``.

    ``None`` when the source is shorter than a complete zlib stream (a two-byte header and
    the four-byte trailer), cannot seek, or fails its seek to the end;
    :class:`_ZlibAdlerCheckStream` then goes straight to its standard-library
    confirmation. A read of the trailer that fails raises. Restores a stream source's
    position.
    """
    trailer = _source_tail(source, size=4, min_length=6)[1]
    if trailer is None:
        return None
    return int.from_bytes(trailer, "big")


class _ZlibStoppedShort(Exception):
    """rapidgzip's output of a zlib stream ended where the standard library's goes on:
    it has more output, or meets the end of the source inside the stream (a cut
    stream). Control flow inside :class:`_ZlibAdlerCheckStream`; never reaches a
    caller."""


class _ZlibFirstStreamEnds(Exception):
    """The standard library's decode of the source ends its first zlib stream at
    ``end``, before the output rapidgzip delivered, and no byte past ``end`` has reached
    the caller. Control flow inside :class:`_ZlibAdlerCheckStream`; never reaches a
    caller."""

    def __init__(self, end: int) -> None:
        super().__init__(end)
        self.end = end


class _ZlibAdlerCheckStream(_EndCheckStream):
    """Check a zlib stream's Adler-32 after rapidgzip, as a backstop to its own check.

    rapidgzip 0.16 decoded a zlib stream with a damaged body or a wrong Adler-32 without
    an error: it could return the whole stream, or a shorter one, as good data. 0.17
    checks each stream's own Adler-32, and this check stays behind it. The standard
    library raises on the same input, and an accelerator must not change whether a
    damaged source raises. This wrapper keeps an Adler-32 of the output from offset 0 up
    to a frontier, and when the frontier reaches the end compares it to the trailer (the
    last four bytes of the compressed source, read before the child starts).

    A seek does not forfeit the check. A seek back stays behind the frontier; a seek
    forward past it reads the bytes in between, so the Adler-32 still covers them. A
    reader that skips member data by seeking (the TAR reader over ``tar.zz``) therefore
    still gets the check when it reaches the end. rapidgzip decodes the skipped bytes to
    seek past them anyway; what the read-through adds is their transfer from the child
    and one ``zlib.adler32`` pass. For a reader that only skips, such as a listing, that
    transfer is the whole cost: the full decompressed stream, once, where a plain seek
    moved no output. It is paid at most once per stream, and only under an explicit
    ``ON``. Nothing is checked on a stream that is never read to its end, and neither
    does the standard library check one: it verifies the trailer only when it consumes
    the end of the stream, so the parity holds at both ends.

    A mismatch has two causes: damage, or several zlib streams one after another
    (rapidgzip decodes all of them, so the trailer is only the last stream's). The
    wrapper tells them apart by decoding the source again with the standard library,
    which reads only the first stream and reports what follows it as trailing data.
    When that first stream ends before the output rapidgzip delivered, and no byte past
    its end has reached the caller yet, the read is handed to the standard library at
    the end of the first stream (:class:`_ZlibFirstStreamEnds`): a completing
    ``read()`` returns only the bytes before it, and a seek to the end lands there, as
    with the accelerator off. The cases that reach the end that way are a completing
    ``read()``, which the readers' ``read`` without ``max_bytes`` uses, and a seek past
    the frontier. A layer above that makes a completing ``read()`` in bounded steps, as
    the ratio check does, says so (:meth:`hold_output`), and gets the same end. A reader
    that took the rest in bounded reads of its own already has bytes from past
    the first stream when the end shows up, which cannot be taken back; there the decode
    goes on, one zlib stream after another, until it has as many bytes as rapidgzip
    delivered, and that output is accepted. Every decode must succeed and reproduce the
    delivered length and Adler-32; otherwise the read or seek that reached the end raises
    :class:`StreamChecksumError`. The second decode runs only on a mismatch, so a last
    trailer that matches the Adler-32 of several streams (forged, or after empty ones)
    is accepted, and every stream is content (an accepted difference, handbook
    ``gzip.md`` §5).

    A stream opened with ``refuse_input_after_end`` (``refuse_after_end``: a container
    coder's data, such as a XAR member) takes no second stream at all. When the
    second decode finds the first stream ending before the output rapidgzip
    delivered, the read or seek that reached the end raises
    :class:`DataAfterEndError`, as the standard library does at that end, whatever
    the caller has read, and so does any input left after a first stream that ends
    exactly there (an empty second stream, whose trailer is the Adler-32 of nothing).
    Only a last trailer that matches every stream, forged, gets past, since the second
    decode runs only on a mismatch.

    A third cause is a cut stream: rapidgzip reads a zlib stream cut inside its body
    as a shorter whole one, with no error, and can stop before output the standard
    library still decodes. When that decode agrees with every byte delivered and then
    goes on, or runs out of source, the read is handed to the standard library
    (``switch_to_stdlib`` on the ``_StdlibOnAcceleratorError`` inside) at the position
    delivered so far. It delivers what it delivers with the accelerator off, and
    raises its own :class:`TruncatedError`, with one exception: when the container
    declared a size, the ``VerifyingStream`` that ``_wrap_accelerated_length`` puts
    outside this class owns the read that reaches that size. Its probe past the size
    meets the cut, and a failed verifying event withholds that read's chunk (see
    ``MemberVerifier.read`` in ``verify.py``), so up to one chunk fewer arrives than
    with the accelerator off. The error type is the same.

    The check runs on the call that reaches the end (ADR 0014: never from ``close()``),
    and a verdict once raised is raised again at every later end of data.

    A read, and the read-through of a seek, take bytes from the decoder and then count
    them. An interrupt (Ctrl-C) between the two is answered by taking the position from
    the decoder (:meth:`_after_interrupt`) and reading the bytes that were not summed
    again before the next read (:meth:`_cover_gap`), so the check still covers the
    whole output.
    """

    readinto_passthrough = False

    def __init__(
        self,
        inner: _StdlibOnAcceleratorError,
        *,
        views: _SourceViews,
        trailer: int | None,
        natives: Natives = IN_PROCESS,
        refuse_after_end: bool = False,
    ) -> None:
        super().__init__(inner)
        self._natives = natives
        self._refuse_after_end = refuse_after_end
        # The same object as ``_inner``, typed: the cut-stream handover calls it.
        self._takeover = inner
        self._views = views
        self._trailer = trailer
        self._pos = 0
        # The end of the furthest bytes read() has returned. A seek's read-through
        # moves the frontier, not this.
        self._returned = 0
        # Where the reads whose bytes the layer above holds back started, while they
        # last (``hold_output``): ``_returned`` stays there.
        self._held_from: int | None = None
        # Output bytes [0, frontier) are covered by the Adler-32 (1 for the empty string).
        self._sum = _OutputChecksum(zlib.adler32, 1)
        self._checked = False
        self._verdict: KeptError | None = None
        # An interrupt stopped a call and the decoder could not say where it stood
        # (``_after_interrupt``). A seek that the decoder serves places it again.
        self._position_lost: KeptError | None = None

    @override
    def read(self, size: int | None = -1, /) -> bytes:
        self._checkClosed()
        if self._position_lost is not None and size != 0:
            # Before the read to the end notes where it starts: on a failure it seeks
            # back there, and that seek would place the decoder at a position nobody
            # knows to be the caller's, and end the refusal without a seek of theirs.
            self._position_lost.raise_again()
        return super().read(size)

    @override
    def _read(self, size: int, /) -> bytes:
        self._checkClosed()
        if size == 0:
            return b""
        if self._position_lost is not None:
            self._position_lost.raise_again()
        try:
            return self._read_counted(size)
        except BaseException as e:
            if is_interrupt(e):
                self._after_interrupt(e)
            raise

    def _read_counted(self, size: int) -> bytes:
        """:meth:`_read`, which follows the decoder if an interrupt stops this."""
        if not self._checked and self._pos > self._sum.frontier:
            self._cover_gap()
        start = self._pos
        data = self._inner.read(size)
        if data:
            self._count(data)
            if size < 0:
                # A completing read: reach the end now, so the check raises from this
                # read rather than leave the caller to find it on a later one.
                buf = bytearray(data)
                _drain_into(self._inner, buf, self._count)
                tail = self._at_end(size, start)
                # Where the standard library took over: _at_end put _pos there, then
                # moved it on by the tail it read. With no handover the tail is empty
                # and this is the end of data. Bytes of this read past that point (a
                # second zlib stream) are dropped.
                handover = self._pos - len(tail)
                # The end can lie before this read, in the reads held before it.
                del buf[max(0, handover - start) :]
                buf += tail
                data = bytes(buf)
        else:
            data = self._at_end(size, start)
        if self._held_from is None:
            self._returned = max(self._returned, start + len(data))
        return data

    def hold_output(self, held: bool) -> bool:
        if held:
            self._held_from = self._pos
        else:
            # Also after a failed read, whose bytes the holder keeps for a retry: they
            # count as the caller's then, as before bounded reads of its own.
            self._held_from = None
            self._returned = max(self._returned, self._pos)
        return True

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._checkClosed()
        if whence == io.SEEK_CUR:
            # Absolute before any read-through moves the position it is relative to.
            offset, whence = self._pos + offset, io.SEEK_SET
        try:
            if not self._checked:
                if whence == io.SEEK_END:
                    self._read_through(None)
                elif offset > self._sum.frontier:
                    self._read_through(offset)
        except BaseException as e:
            if is_interrupt(e):
                self._after_interrupt(e)
            raise
        self._seek_inner(offset, whence)
        return self._pos

    @override
    def tell(self, /) -> int:
        self._checkClosed()
        return self._pos

    def _seek_inner(self, offset: int, whence: int = io.SEEK_SET) -> None:
        try:
            self._pos = self._inner.seek(offset, whence)
        except BaseException:
            # It may have moved part of the way, and the next read is summed at
            # ``_pos``.
            with suppress(Exception):
                self._pos = self._inner.tell()
            raise
        self._position_lost = None  # the decoder placed itself

    def _after_interrupt(self, interrupt: BaseException) -> None:
        """Stand where the decoder stands, after an interrupt (Ctrl-C) stopped a read
        or the read-through of a seek. Not after a stop of the caller's own that a
        callback raised and archivey carries (``is_interrupt``): a call raised that
        one, so nothing was taken and left uncounted.

        Each takes bytes from the decoder and then counts them (:meth:`_count`). An
        interrupt between the two leaves ``_pos`` behind the decoder, and the next
        read would return the decoder's bytes as the ones at ``_pos``. The bytes of
        the stopped call are lost to the caller, as after any interrupt; the position
        says where the next read starts. The Adler-32 is not lost: bytes that were
        taken and not summed lie between the frontier and the position, and the next
        read or seek reads them again first (:meth:`_cover_gap`, :meth:`seek`).
        """
        try:
            self._pos = self._inner.tell()
        except ArchiveyUsageError as refusal:
            # The decoder refuses for a reason of its own (the interrupt stopped it
            # part way): every read here raises that until a seek places it. Not for
            # an interrupt of the caller's own, as below; the decoder goes on
            # refusing by itself, and a stop that ``_cover_gap`` kept stays kept.
            if lost_bytes_on_interrupt(interrupt):
                self._position_lost = KeptError.of(refusal)
        except Exception:  # noqa: BLE001 - whatever the reason, the position is unknown
            # Not for an interrupt the caller's own source or callback raised
            # (``lost_bytes_on_interrupt``): the layer it passed through raises it
            # again on every later read, and a refusal here would hide it.
            if lost_bytes_on_interrupt(interrupt):
                self._lose_position()

    def _lose_position(self) -> None:
        self._position_lost = KeptError.of(
            ArchiveyUsageError(
                "Cannot read on in this stream: an interrupt stopped a read part "
                "way, and the stream cannot say how many bytes that read took. Seek, "
                "or open it again."
            )
        )

    def _cover_gap(self) -> None:
        """Sum the bytes between the frontier and the position, which an interrupted
        call took from the decoder and did not count, and come back to the position.

        Without this the frontier would stay behind for good: no later piece would
        continue it, and the check at the end would judge a prefix of the output.
        """
        target = self._pos
        try:
            self._read_through(target)
        except BaseException as exc:
            # The layers above still count from ``target``.
            with suppress(Exception):
                self._seek_inner(target)
            if self._pos != target:
                if isinstance(exc, CallerStop) or from_callers_source(exc):
                    # The caller's own stop: every later read raises it again, as
                    # itself, until a seek places the decoder.
                    self._position_lost = KeptError.of(exc)
                else:
                    self._lose_position()
            raise

    @override
    def nearest_resume_offset(self, target: int) -> int | None:
        return ask_resume_offset(self._inner, target)

    def _count(self, data: bytes) -> None:
        end = self._pos + len(data)
        if not self._checked:
            self._sum.feed(self._pos, data)
        self._pos = end

    def _read_through(self, target: int | None) -> None:
        """Advance the frontier to ``target`` (``None``: the end) by reading."""
        self._seek_inner(self._sum.frontier)
        while target is None or self._pos < target:
            want = (
                _DRAIN_CHUNK
                if target is None
                else min(_DRAIN_CHUNK, target - self._pos)
            )
            data = self._inner.read(want)
            if not data:
                # The rest of a cut stream, if any, is the read's after this seek.
                self._at_end(0)
                return
            self._count(data)

    def _at_end(self, size: int, start: int = 0) -> bytes:
        """Check the Adler-32 at the end of rapidgzip's output, and return what follows
        it: nothing, or after a handover, the standard library's read of ``size``
        (``0``: none yet) from the position reached.

        ``start`` is where the read that reached the end started (a seek passes 0, and
        repositions afterwards). A handover at the end of the first zlib stream puts
        ``_pos`` there, or at ``start`` when that is later, and a completing read drops
        its bytes past that point."""
        if self._verdict is not None:
            self._verdict.raise_again()
        if self._checked or self._pos < self._sum.frontier:
            return b""
        self._checked = True
        try:
            return self._check_adler(size, start)
        except ArchiveyError:
            raise  # a verdict (kept above), or the standard library's after a handover
        except BaseException:
            # No verdict (the source, memory, Ctrl-C): the read that met the end seeks
            # back to where it started, so the check stays armed for the retry.
            if not self._takeover.switched:
                self._checked = False
            raise

    def _check_adler(self, size: int, start: int) -> bytes:
        """The check of :meth:`_at_end`, which arms it and runs it once: call that."""
        if self._trailer == self._sum.value:
            # Trusted knowing it may cover several zlib streams: rapidgzip delivers
            # them all, so a last trailer matching all of them (forged, or after empty
            # streams) makes every stream content, for a read or a seek to the end. An
            # accepted difference: telling it apart costs a second decode (gzip.md §5).
            return b""
        try:
            self._confirm_with_stdlib()
        except _ZlibStoppedShort:
            return self._hand_to_stdlib(size)
        except _ZlibFirstStreamEnds as first:
            if self._held_from is not None:
                start = self._held_from
            self._pos = max(first.end, start)
            return self._hand_to_stdlib(size, at=self._pos)
        except (StreamChecksumError, DataAfterEndError) as exc:
            # Kept as a copy: the raised instance's traceback holds this frame,
            # which holds the codec (kept_errors).
            self._verdict = KeptError.of(exc)
            raise
        return b""

    def _hand_to_stdlib(self, size: int, at: int | None = None) -> bytes:
        self._takeover.switch_to_stdlib(at)
        if size == 0:
            return b""
        data = self._inner.read(size)
        self._pos += len(data)
        return data

    def _confirm_with_stdlib(self) -> None:
        """Decode the source again with the standard library, up to the output
        rapidgzip delivered, and compare.

        Raises :class:`StreamChecksumError` when the two disagree on those bytes, and
        :class:`_ZlibStoppedShort` when they agree and the standard library has more
        to say past them: more output, or the end of the source inside the stream.
        Raises :class:`_ZlibFirstStreamEnds` when the first zlib stream ends before
        those bytes do and the caller has none of the bytes past its end, and
        :class:`DataAfterEndError` there whatever the caller has under
        ``refuse_after_end``.
        """
        produced = 0
        adler = 1
        decoder = self._natives.zlib_decompressobj()
        pending = b""
        stopped_short = False
        first = True
        try:
            with self._views.view() as f:
                while produced <= self._sum.frontier:
                    if decoder.eof:
                        if produced == self._sum.frontier:
                            if self._refuse_after_end and (
                                decoder.unused_data or f.read(1)
                            ):
                                # Input after the stream that rapidgzip read on
                                # into without output: an empty zlib stream.
                                raise input_after_end_error("zlib", produced)
                            break
                        if self._refuse_after_end:
                            # A container coder's data is one zlib stream; the
                            # standard library raises the same at this end.
                            raise input_after_end_error("zlib", produced)
                        if first and self._returned <= produced:
                            # zlib checked this stream's Adler-32. Without the
                            # accelerator the read ends here, and the standard
                            # library reports the rest as trailing data.
                            raise _ZlibFirstStreamEnds(produced)
                        first = False
                        # The next of several zlib streams one after another.
                        pending = decoder.unused_data
                        release_decoder(decoder)
                        decoder = self._natives.zlib_decompressobj()
                        continue
                    if not pending:
                        pending = f.read(1 << 16)
                        if not pending:
                            stopped_short = True
                            break
                    # Bounded output per call: a damaged body can expand without limit.
                    out = decoder.decompress(pending, 1 << 20)
                    pending = decoder.unconsumed_tail
                    # Only the bytes rapidgzip delivered are compared.
                    adler = zlib.adler32(out[: self._sum.frontier - produced], adler)
                    produced += len(out)
        except zlib.error as exc:
            raise StreamChecksumError(
                f"Error reading zlib stream: {exception_detail(exc)}"
            ) from exc
        finally:
            release_decoder(decoder)
        if adler == self._sum.value and (
            stopped_short or produced > self._sum.frontier
        ):
            raise _ZlibStoppedShort
        if produced != self._sum.frontier or adler != self._sum.value:
            raise StreamChecksumError(
                "zlib stream is damaged: the data does not match its Adler-32 "
                "(found by the check after the rapidgzip accelerator)"
            )


class _DeflateEndCheckStream(_EndCheckStream):
    """Check that a raw DEFLATE stream rapidgzip ends without an error reached its end.

    rapidgzip ends a raw DEFLATE stream cut after a whole block, or inside its last
    one, with no error: it returns the output so far, then ``b""`` (found by the
    accelerator fuzz targets). The standard library raises ``TruncatedError`` there,
    since the stream never reached a final block. A declared size does not catch it:
    when the size equals the output before the cut, the ``VerifyingStream`` outside
    sees a complete member.

    So when rapidgzip's output ends, this wrapper decodes the stream again with zlib
    (:func:`~archivey.internal.streams.codecs.deflate_resume.stream_end`). Raw DEFLATE
    has no checksum, so that decode is a full answer:

    - zlib reaches a final block: the stream is whole.
    - zlib does not reach a final block (a cut or damaged stream): the read goes to the
      standard library (``switch_to_stdlib`` on the ``_StdlibOnAcceleratorError``
      inside), which gives the verdict it gives with the accelerator off.
    - With ``refuse_input_after_end``, any byte of the source after the final block
      zlib reaches, a zero too, raises :class:`DataAfterEndError`, as the standard
      library does. A second stream is the one exception, below.

    zlib decodes from a resume point before the end, or from the start when there is
    none, so the check costs a decode of the tail after that point, not of the whole
    stream. Without the flag it is the newest point the stream kept (``resume_point``),
    since any point gives the same answer. Under it, the point can change the verdict
    (below), so it is the last point of rapidgzip's complete index before the end
    (``end_check_point``), which does not depend on how far the child had decoded when
    the stream kept its points.

    Every shipped caller sets ``refuse_input_after_end``: raw DEFLATE is a ZIP member
    or a 7z coder, and both readers set it. A decode from a resume point sees only the
    stream that the point lies in. When rapidgzip read on into a second stream and the
    point lies in it, that stream ends at the end of the input, and the check finds no
    input after it: the read returns both streams, where the standard library refuses
    the second one. Finding the first stream's end would take a decode from the start,
    which costs as much as the standard-library read the accelerator replaces
    (maintainer decision, 2026-10-24). The size and CRC that the container declares
    still apply, so only a member whose sizes and CRC cover both streams reads; no
    known writer makes one. A second stream that does not hold the point is input
    after the stream whose end the check finds, and is refused.

    zlib parses only the tail. The output before the point is rapidgzip's alone: the
    member's CRC checks it where the container declares one, and the accelerator fuzz
    targets compare rapidgzip with zlib, but a stretch rapidgzip decodes and zlib would
    refuse is not caught here.

    The view is not guarded against ``OSError`` as the gzip member scan is: raw DEFLATE
    is container-only, so the view is a sibling of the handle the decode itself reads,
    and an error from it is the caller's source failing, which reaches the caller.

    The check runs once, on the first read or seek that meets the end of rapidgzip's
    output (ADR 0014: never from ``close()``), and is spent after it. A completing
    ``read()`` reaches the end itself so that it raises. A seek short of the end leaves
    the check armed. A seek that stops at the end (a seek to the end, or one rapidgzip
    clamped) runs the same check a read there runs, at the same offset: raw DEFLATE has
    no checksum that a skipped stretch of output would leave behind. When the standard
    library takes over, it seeks to the caller's target, and raises or holds that
    position, as with the accelerator off. After a takeover the standard library owns
    the end. With a declared size, the ``VerifyingStream`` probe past that size is the
    read that meets the end, and a failed verifying event withholds its chunk (as for
    zlib, see :class:`_ZlibAdlerCheckStream`): the error type is the same as with the
    accelerator off, and up to one chunk fewer arrives.
    """

    readinto_passthrough = False

    def __init__(
        self,
        inner: _StdlibOnAcceleratorError,
        *,
        views: _SourceViews,
        refuse_input_after_end: bool = False,
        natives: Natives = IN_PROCESS,
    ) -> None:
        super().__init__(inner)
        self._natives = natives
        # The same object as ``_inner``, typed: the handover calls it.
        self._takeover = inner
        self._views = views
        self._refuse_input_after_end = refuse_input_after_end
        self._checked = False

    @override
    def _read(self, size: int, /) -> bytes:
        self._checkClosed()
        if size == 0:
            return b""
        data = self._inner.read(size)
        if data and size >= 0:
            return data
        if not data:
            return self._inner.read(size) if self._hands_over_at_end() else data
        # A completing read: reach the end now, so the check raises from this read.
        buf = bytearray(data)
        _drain_into(self._inner, buf)
        if self._hands_over_at_end():
            buf += self._inner.read(size)
        return bytes(buf)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        result = super().seek(offset, whence)
        if _seek_reached_end(offset, whence, result) and self._hands_over_at_end():
            # The standard library decodes now: it seeks to the caller's place, or
            # raises as it does with the accelerator off.
            return super().seek(offset, whence)
        return result

    def decode_to(self, target: int) -> int:
        # As ``seek``: a move that stops short of ``target`` met the end, and the end
        # check runs there, so this layer never reports an end its seek would refuse.
        # (A member's ratio check also seeks to the end afterwards, which checks too.)
        result = decode_to(self._inner, target)
        if result < target and self._hands_over_at_end():
            return decode_to(self._inner, target)
        return result

    @override
    def nearest_resume_offset(self, target: int) -> int | None:
        return ask_resume_offset(self._inner, target)

    def _hands_over_at_end(self) -> bool:
        """Check the end of rapidgzip's output, once; return whether the standard
        library took over there, so that the caller's read or seek goes to it."""
        if self._checked or self._takeover.switched:
            return False
        self._checked = True
        try:
            return self._check_stream_end()
        except ArchiveyError:
            raise  # a verdict: bytes after the end
        except BaseException:
            # No verdict (the source, memory, Ctrl-C): the read that met the end seeks
            # back to where it started, so the check stays armed for the retry.
            if not self._takeover.switched:
                self._checked = False
            raise

    def _check_stream_end(self) -> bool:
        """The check of :meth:`_hands_over_at_end`, which arms it and runs it once:
        call that."""
        end = self._takeover.position
        accelerator = self._takeover.accelerator
        # Under the flag the point can change the verdict, so it is the same on every
        # run on one machine (end_check_point); without it, any kept point gives the
        # same answer.
        name = "end_check_point" if self._refuse_input_after_end else "resume_point"
        find_point = getattr(accelerator, name, None)
        point = None if find_point is None else find_point(end)
        with self._views.view() as f:
            found, input_after = stream_end(
                f,
                point,
                end,
                check_input_after=self._refuse_input_after_end,
                natives=self._natives,
            )
        if found is not None:
            if input_after:
                raise input_after_end_error("deflate", found)
            return False
        self._takeover.switch_to_stdlib()
        return True


class _ZlibErrorCodec(_DeflateFamilyCodec):
    """Shared zlib/deflate error taxonomy for raw deflate and zlib-wrapped deflate."""

    # The stream's name in messages.
    _label: str

    @override
    def translate(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, zlib.error):
            # A zlib stream's Adler-32 failing is a whole-stream checksum.
            return zlib_error(exc, self._label)
        return None


class DeflateCodec(_ZlibErrorCodec):
    codec = Codec.DEFLATE
    _label = "deflate"

    @override
    def _open_stdlib(self, source: CodecSource, config: StreamConfig) -> BinaryIO:
        # Stdlib raw deflate; a backward seek re-decodes from the nearest zlib snapshot,
        # or from the start (see rewind_warning).
        # Under rapidgzip it is also the takeover's decoder, so bytes after the stream
        # that rapidgzip fails on are refused there too (refuse_input_after_end).
        return _stdlib_zlib(source, config, wbits=RAW_DEFLATE_WBITS)

    @override
    def _leaves_to_stdlib(self, source: CodecSource, config: StreamConfig) -> bool:
        # rapidgzip would decode a gzip, zlib or bzip2 stream here; the standard
        # library reads it as raw DEFLATE, as it does with the accelerator off. No
        # encoder starts raw DEFLATE like zlib: that first byte is a stored block
        # with nonzero padding bits. ``BZh`` and a digit is a possible start, so a
        # real stream that has it decodes without the accelerator.
        return _rapidgzip_may_read_as_another_format(source)

    @override
    def _end_check(
        self,
        source: CodecSource,
        config: StreamConfig,
        accel_source: CodecSource,
        views: _SourceViews,
    ) -> Callable[[_StdlibOnAcceleratorError], BinaryIO] | None:
        refuse = config.refuse_input_after_end
        natives = config.natives
        return lambda stream: _DeflateEndCheckStream(
            stream, views=views, refuse_input_after_end=refuse, natives=natives
        )

    @override
    def _accelerated_limit(
        self, params: CodecParams, config: StreamConfig
    ) -> int | None:
        # zlib ends the member at the stream's final block; rapidgzip reads on into
        # whatever follows. The standard library decides both a data error and output
        # past the declared size (_StdlibOnAcceleratorError). ZIP declares the size
        # as the member's; a 7z coder declares it as its unpack size.
        if config.expected_decompressed_size is not None:
            return config.expected_decompressed_size
        return params.unpack_size


def _zlib_header_plausible(prefix: bytes) -> bool:
    """The RFC 1950 CMF/FLG grammar — the zlib probe's cheap gate before a decode.

    zlib's 2-byte header is not a true magic (the same prefix begins many raw-deflate
    streams and can occur in arbitrary data), so it only decides whether the decode that
    actually confirms a zlib stream is worth attempting. The grammar is *stated* rather
    than enumerated: an allow-list of common headers reads as data, and the four-entry
    one this replaced silently excluded six of the seven legal window sizes — a reader
    could not tell a deliberate exclusion from an oversight.

    ``FDICT`` is accepted: a preset dictionary is valid zlib, and whether archivey holds
    that dictionary is the decode's answer, not the header's.

    66 of the 65 536 ``(CMF, FLG)`` pairs satisfy this, against 4 before — a wider
    fail-fast gate, taken deliberately in the false-negative direction (a real stream
    archivey cannot open is a hard failure; a probe false positive is a graded one).
    """
    if len(prefix) < 2:
        return False
    cmf, flg = prefix[0], prefix[1]
    if cmf & 0x0F != 8:  # CM: deflate is the only compression method zlib defines
        return False
    if cmf >> 4 > 7:  # CINFO: window sizes 512 B – 32 KiB
        return False
    return (cmf * 256 + flg) % 31 == 0  # FCHECK


class ZlibCodec(_ZlibErrorCodec):
    codec = Codec.ZLIB
    checks_content = True
    _label = "zlib"
    stream_format = StreamFormat.ZLIB
    extension_aliases = (".zlib",)
    # No exact magic: zlib's 2-byte header is too unspecific, so it is recognized by a content
    # probe that gates on that header before decoding.

    @override
    def _open_stdlib(self, source: CodecSource, config: StreamConfig) -> BinaryIO:
        # Stdlib zlib; a backward seek re-decodes from the nearest zlib snapshot, or
        # from the start (see rewind_warning).
        return _stdlib_zlib(source, config)

    @override
    def _leaves_to_stdlib(self, source: CodecSource, config: StreamConfig) -> bool:
        # Not a zlib header rapidgzip accepts: it would decode a gzip member, a
        # bzip2 stream or raw DEFLATE, and the standard library raises at the
        # first read, as it does with the accelerator off.
        return not _rapidgzip_reads_as_zlib(source)

    @override
    def _end_check(
        self,
        source: CodecSource,
        config: StreamConfig,
        accel_source: CodecSource,
        views: _SourceViews,
    ) -> Callable[[_StdlibOnAcceleratorError], BinaryIO] | None:
        # Read through the view, which can move the caller's stream under it; put
        # that back, since an AUTO open whose child cannot start decodes from it.
        with _restoring_position(source):
            trailer = _zlib_adler_trailer(accel_source)
        natives = config.natives
        refuse = config.refuse_input_after_end
        return lambda stream: _ZlibAdlerCheckStream(
            stream,
            views=views,
            trailer=trailer,
            natives=natives,
            refuse_after_end=refuse,
        )

    @override
    def content_probe(
        self,
        prefix: bytes,
        *,
        source_length: int | None = None,
        read_at: ProbeReadAt | None = None,
        charge_decode: ProbeChargeDecode | None = None,
        isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES,
        decoder_limits: DecoderLimits = DecoderLimits(),
    ) -> ProbeVerdict:
        """Recognize a zlib stream: an RFC 1950 CMF/FLG header (fail-fast) that then decodes."""
        return probe_verdict(
            _zlib_header_plausible(prefix)
            and self._decodes_sample(
                prefix,
                source_length=source_length,
                isolation=isolation,
                decoder_limits=decoder_limits,
            )
        )
