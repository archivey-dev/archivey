"""Seek-point plumbing shared by the decompressing streams.

``ask_resume_offset`` is the rewind-cost query used by
``ArchiveStreamImpl._maybe_warn_rewind``. This is an archivey concept — seek-point tables
on decompressing streams. Implementations:

- own a table — ``DecompressorStream``, ``RapidgzipChildStream`` (the child's index)
- preserve that offset space — ``ArchiveStream``, ``VerifyingStream``, and each
  ``DelegatingStream`` with ``forwards_resume_offset``
- translate the offset space — ``AesDecryptStream`` (ciphertext to plaintext),
  ``SlicingStream`` (contiguous window; ``SharedView`` inherits it)

A ``DelegatingStream`` answers ``None``, unless its class sets
``forwards_resume_offset``: its offsets are then its inner's, and it passes the
question on.

The duck-typing helper itself is generic ``getattr`` plumbing, so it lives in
:mod:`archivey.internal.streams.streamtools.binaryio` and this module
re-exports it as the archivey-facing name.

:class:`ResumeReachedStreamEnd` is the signal both mid-stream resume decoders
(``deflate_resume`` and ``bzip2_blocks``) raise when they cannot give a verdict.
"""

from __future__ import annotations

import io
from contextvars import ContextVar

from archivey.internal.streams.streamtools.binaryio import ask_resume_offset
from archivey.internal.streams.verification import MAX_WRAPPER_DEPTH

__all__ = [
    "ResumeReachedStreamEnd",
    "ask_resume_offset",
    "ask_seek_resume_offset",
    "hold_for_planned_seek",
    "planning_seek",
    "restarts_follow_decoding",
    "tell_expected_seek",
]

# Inside ``ask_seek_resume_offset``: the reports held for the planning caller.
_PLANNING_SEEK: ContextVar[list[BaseException] | None] = ContextVar(
    "archivey_planning_seek", default=None
)


def restarts_follow_decoding(stream: object | None) -> bool:
    """Whether the seek-point table under ``stream`` holds only points its decoder has
    already decoded past, so that a forward seek through one skips no decoding.

    rapidgzip's index is such a table: its prefetch decodes ahead of the reader and
    indexes what it decoded (``RapidgzipChildStream.restarts_follow_decoding``). A
    table read from the file (bgzip blocks, a Seekable Zstandard seek table) is not:
    a seek through it jumps bytes that are never decoded. Follows ``_inner`` from
    ``stream`` down to the layer that answers, and a ``BufferedReader``'s raw stream,
    as the verification walks do.
    """
    for _ in range(MAX_WRAPPER_DEPTH):
        if stream is None:
            return False
        if getattr(stream, "restarts_follow_decoding", False) is True:
            return True
        if isinstance(stream, io.BufferedReader):
            stream = stream.raw
        else:
            stream = getattr(stream, "_inner", None)
    return False


def tell_expected_seek(inner: object | None, offset: int) -> None:
    """Tell ``inner`` that its reader will seek to ``offset``, so that it can make the
    restart there cheap (``expect_seek_to``).

    It is a hint about cost, never about content: a stream may ignore it, and the
    bytes a later seek returns are the same either way. ``DecompressorStream`` acts on
    it, for a decoder that can save its state anywhere (zlib). The wrappers that keep
    its offsets (``ArchiveStreamImpl``, the counting and ratio streams) pass it on. A
    stream without the method ends it there: a layer that moves offsets must not
    pass on an offset it has not translated.
    """
    expect = getattr(inner, "expect_seek_to", None)
    if expect is not None:
        expect(offset)


def ask_seek_resume_offset(
    inner: object | None, target: int
) -> tuple[int | None, BaseException | None]:
    """``ask_resume_offset`` for a caller about to seek ``inner`` to ``target``.

    The plain query reads each seek-point table as it stands, so a diagnostic never
    changes the cost it reports. A caller planning a seek wants the answer the seek
    itself would act on: a ``DecompressorStream`` builds its index on a forward seek
    (an lzip or xz trailer read) and may then jump. While this call runs, such a
    stream builds that index first (:func:`planning_seek`). The flag rides a context
    variable, so the wrappers that forward the query need no change.

    Returns the resume point and the first report that index build escalated, if
    any. The report belongs to the seek being planned, so the caller raises it once
    that seek has moved, as the stream's own seek would have (or drops it with the
    plan). Nothing is left on the stream for an unrelated later call to raise.
    """
    held: list[BaseException] = []
    token = _PLANNING_SEEK.set(held)
    try:
        resume = ask_resume_offset(inner, target)
    finally:
        _PLANNING_SEEK.reset(token)
    return resume, held[0] if held else None


def planning_seek() -> bool:
    """True inside :func:`ask_seek_resume_offset`: answer for the seek about to run."""
    return _PLANNING_SEEK.get() is not None


def hold_for_planned_seek(report: BaseException) -> None:
    """Hand a report escalated while planning a seek to the planning caller.

    Only valid inside :func:`ask_seek_resume_offset` (:func:`planning_seek` is true).
    The first report is kept; a block raises once.
    """
    held = _PLANNING_SEEK.get()
    assert held is not None, "hold_for_planned_seek outside a planned seek"
    if not held:
        held.append(report)


class ResumeReachedStreamEnd(Exception):
    """A decode resumed mid-stream reached the end of its stream. The stream's checksum
    covers output from before the resume point, which this decode cannot check, so the
    caller decodes again from the start.

    Raised by ``DeflateResumeDecoder`` (the gzip CRC-32 or zlib Adler-32) and by
    ``Bzip2BlockDecompressor`` resumed at a point whose combined CRC is not known, or
    was read from rapidgzip's index and does not match at the end (the bzip2
    takeover's points, ``Bzip2BlockStart.from_index``).

    It is control flow, not an error a caller may see: it is not an ``ArchiveyError``.
    Only ``_StdlibOnAcceleratorError`` in ``codecs/stdlib_takeover.py`` adds resume points to a
    decoder, and every call of its that can decode catches it: ``read`` (``readinto``
    and ``readall`` go through it) and ``seek``, which decodes only before the switch
    (rapidgzip's own seek) or for a ``SEEK_END`` that finds the size: the decoder's
    other seeks decode at the next read. A new caller of either decoder
    must catch it the same way.
    """
