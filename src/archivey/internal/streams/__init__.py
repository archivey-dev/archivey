"""Compressed + seekable stream layer used by format backends.

Backends never import codec libraries directly; they compose the pieces below
(see ``dev-docs/topics/member-streams.md`` and ``dev-docs/topics/seeking.md``).

How a member stream is stacked, from the archive's bytes up to the object the caller
reads (a typical ZIP member; other formats leave out or reorder layers):

1. **The archive source.** The caller's file or stream, shared by every open member
   (``streamtools.SharedSource``), or behind a lock held across each seek and read
   (``streamtools.LockedStream``), for a reader whose concurrent members share one
   handle.
2. **The member's extent.** A slice (``streamtools.SlicingStream``; a ``SharedView``
   over a ``SharedSource``) bounds every read and seek to the member's bytes.
3. **Decryption**, for an encrypted member (:mod:`.crypto`).
4. **Decompression.** A codec stream from :mod:`.codecs`, most often a
   :class:`~archivey.internal.streams.decompressor_stream.DecompressorStream`. It
   also does the seeking within the decoded bytes, from the seek points it knows.
5. **The public stream.** ``ArchiveStreamImpl`` (:mod:`.archive_stream`) translates
   errors, runs the member's length and digest checks in most cases (:mod:`.verify`),
   and reports what the layers below proved (:mod:`.verification`).

A compressed TAR swaps 2 and 4: one codec stream decodes the whole archive, and each
member is a slice of its output. A solid 7z folder or RAR block does the same through
``streamtools.SolidBlockReader``. A member stream that can only read forward (an
``unrar`` pipe) gets seeking from :mod:`.respawn`; a file stored as blocks that each
decode on their own, from :mod:`.blocks`.

Package map:

- :mod:`.streamtools` — codec-/format-agnostic ``BinaryIO`` plumbing (slice, lock,
  shared views, solid demux). Must not import the rest of archivey.
- :mod:`.codecs` — everything specific to one codec: ``Codec`` / ``StreamCodec`` /
  ``open_codec_stream`` (the uniform pull-based codec table + detection signals), each
  codec's ``<name>_codec`` descriptor, and its engine beside it (``<name>_decoder``,
  framing and resume helpers, the 7z branch filters, the PPMd and rapidgzip child
  processes).
- :mod:`.decompressor_stream` — seekable decode *engine* (``DecompressorStream`` +
  ``Decoder`` protocol) that the codec decoders plug into.
- :mod:`.child_process` — spawning and reaping the codec child processes.
- :mod:`.kept_errors` — keeping an error a stream raises again without its frames
  (shared by ``codecs`` and the streams above them).
- :mod:`.lazy_optional` — ``LazyOptional``: an optional package imported on first use
  (shared by ``codecs`` and ``crypto``, so it sits below both).
- :mod:`.native_memory` — what PyPy's GC is told about in-process decoders' native
  buffers, and the liblzma end a decoder's close calls (shared by ``codecs`` and the
  engine, so it sits below both).
- :mod:`.archive_stream` — ``ArchiveStreamImpl``, the member/codec handle behind the
  public ``ArchiveStream``: exception translate+stamp, lazy open, nested collapse,
  fused digest verify, lease/finalizer.
- :mod:`.small_member_stream` — ``SmallMemberStream``: a pass's stream,
  which reads a small member in one step or turns into the ordinary one.
- :mod:`.resume` — re-exports ``ask_resume_offset`` (rewind-cost query; the
  helper lives in ``streamtools.binaryio`` as generic ``getattr`` plumbing,
  named exception in that package's docstring).
- :mod:`.verify` — ``MemberVerifier``, held on the public stream in most cases, and
  ``VerifyingStream``, a layer of its own for checks that must sit below another
  wrapper (over an accelerated codec, a length backstop; under ZIP's wrapper, a
  ZipCrypto member's CRC).
- :mod:`.verification` — what each layer of a member stream has proved
  (``ask_verification_proofs``), for ``ArchiveStream.verified``.
- :mod:`.stream_level` — ``StreamLevel``: how far one member stream's reads have
  verified it, and the sync that raises its member's level.
- :mod:`.checked_spans` — the decoded ranges whose block or frame checks passed
  (``CheckedSpans``), so a compressed TAR reader raises the members they cover.
- :mod:`.kept_ranges` — ``KeptRangesStream``: keeps what a seekable member stream
  decodes, so a seek back reads it (``SpoolLimits.max_seek_bytes``).
- :mod:`.respawn` — ``RespawnStream``: seeks over a stream that only reads forward,
  reading through on a forward seek and reopening it on a backward one.
- :mod:`.readahead` — ``ReadAheadStream``: a read buffer over a full-count stream
  that keeps its short-is-terminal rule and holds its errors one read. Outside
  ``streamtools`` because it knows archivey's kept errors and the caller's-source mark.
- :mod:`.decode_ahead` — ``DecodeAhead`` / ``AheadStream``: worker threads decode the
  independent parts of a pass's next members (``ArchiveyConfig.decode_threads``).
- :mod:`.block_ahead` — ``BlockJobs`` / ``InputAhead``: worker threads decode the
  blocks ahead inside one compressed stream (the same setting); each codec's finder
  is in ``codecs``.
- :mod:`.decode_pool` — ``DecodePool``: the threads and the memory that both of these
  share, for the whole process.
- :mod:`.blocks` — ``BlockStream``: a file stored as fixed-size blocks that each
  decode on their own, for ``archivey.formats.block_stream``.
- :mod:`.helper_streams` — the streams behind ``archivey.formats.decoder_stream``,
  ``read_at_stream`` and ``prefixed_stream``; core uses the last two as well.
- :mod:`.read_hints` — the span of the archive a plugin's view (or a decoder over
  one) reads, carried on the stream for the range hint archivey gives.
- :mod:`.crypto` — AES decrypt stages (``[recommended]``). Key derivation stays with
  each format's backend.
- :mod:`.counting` — measurement wrappers (bytes / seeks).
- :mod:`.callers_source` — the mark on an exception raised by the caller's own source
  or callback, which every error translator passes on unchanged.
"""
