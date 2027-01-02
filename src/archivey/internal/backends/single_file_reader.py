"""Single-file compressor backend — one multi-format reader for every standalone codec.

A bare ``.gz`` / ``.bz2`` / ``.xz`` / ``.zst`` / ``.lz4`` / ``.lz`` (lzip) /
``.lzma`` (LZMA Alone) / ``.zz`` (zlib) / ``.br`` (brotli) / ``.Z`` (unix-compress)
stream is presented as a **one-member pseudo-archive**: exactly one ``FILE`` member
whose name is inferred by stripping the codec extension (or ``.uncompressed`` when
there is no known suffix). There is no member table — size/mtime/crc come from
per-codec :class:`~archivey.internal.streams.codecs.MetadataContext` hooks when cheap
(gzip FNAME/mtime, xz/lzip size, …); otherwise they are filled/verified on read via
the shared codec layer.

How it fits: :class:`SingleFileBackend` declares ``RAW_STREAMS``, so the registry
routes every ``(RAW_STREAM, <codec>)`` format that detection or the caller names to
it, and ``open_archive`` gets a :class:`SingleFileReader` back. The reader lists its
one member at open and decodes it through ``open_codec_stream``, like a member of
any other archive.

The backend is codec-agnostic; adding a standalone codec is "add codec + enum +
detection" — no new backend class (see ``dev-docs/formats/single-file.md``). Basic
ZST/LZ4 read is already here, with the seek points ``dev-docs/formats/zstd-lz4.md``
lists.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import BinaryIO, TypeVar

from archivey.config import ArchiveyConfig
from archivey.cost import (
    AccessCost,
    CostReceipt,
    ListingCost,
    StreamCapability,
)
from archivey.diagnostics import Diagnostic, DiagnosticCode, DiagnosticContext
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    StreamNotSeekableError,
    UnsupportedFeatureError,
)
from archivey.internal.backends.single_file_salvage import SegmentMembers
from archivey.internal.base_reader import (
    BaseArchiveReader,
    ReadBackend,
    open_at_script_payload,
)
from archivey.internal.config import (
    stream_config_from_archivey,
    without_accelerators,
)
from archivey.internal.diagnostics_collector import (
    DiagnosticCollector,
    new_occurrence_id,
)
from archivey.internal.format_table import stream_methods
from archivey.internal.naming import (
    COMPRESSED_TAR_SHORT_SUFFIXES,
    archive_file_name,
    infer_member_name_from_archive,
)
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import _PasswordCandidates
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.reader_state import refuse_reentered_read
from archivey.internal.salvage import emit_salvage_unavailable
from archivey.internal.source import ArchiveSource, seeks_to_end_are_cheap
from archivey.internal.streams.archive_stream import MemberStreamParts
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.codecs import (
    Codec,
    MetadataContext,
    open_codec_stream,
    resolve_codec,
    single_file_codecs,
    stream_codec_for_format,
)
from archivey.internal.streams.codecs.lzip_decoder import (
    last_member_is_the_whole_file,
    peek_index_summary,
)
from archivey.internal.streams.codecs.segments import StreamSegment, segment_codec
from archivey.internal.streams.codecs.xz_decoder import (
    last_stream_is_the_whole_file,
)
from archivey.internal.streams.decompressor_stream import (
    DecompressorStream,
    IndexReport,
    PrebuiltIndex,
    probe_streams,
)
from archivey.internal.streams.streamtools import (
    SharedSource,
    SlicingStream,
    read_exact,
)
from archivey.types import (
    ArchiveFormat,
    ArchiveInfo,
    ArchiveMember,
    CompressionMethod,
    MemberStreams,
    MemberType,
    StreamFormat,
)

_T = TypeVar("_T")
# The last bytes a remote tail probe hints: the xz stream footer (12 bytes) or the
# lzip member trailer (20 bytes), with their padding before them. The planner places
# the window by the end of the object (design D2 rule 5), so a later walk steps back
# from it (rule 6); a hint of a whole window would be placed by its start instead.
_TAIL_HINT = 64
# The xz stream padding a remote probe looks past: one minimum planner fetch, the
# window the hint above brings in.
_TAIL_PEEK = 64 * 1024


def _compression_exts() -> frozenset[str]:
    """Lowercased standalone-compression extensions, for the "strip vs append
    .uncompressed" rule in member-name inference. Read from the codecs registered now.
    (The combined ``tar.gz``/``.tgz`` names are detection's concern, not
    single-file naming.)"""
    return frozenset(ext.lower() for c in single_file_codecs() for ext in c.extensions)


_TAR_SHORT_TO_TAR: dict[str, str] = dict.fromkeys(COMPRESSED_TAR_SHORT_SUFFIXES, ".tar")
# One-word suffixes whose file decodes to a file with its own extension: a compressed
# tar, and Firefox's mozlz4 files (``sessionstore.jsonlz4`` holds ``sessionstore.json``).
_SUFFIX_REPLACEMENTS: dict[str, str] = {
    **_TAR_SHORT_TO_TAR,
    ".jsonlz4": ".json",
    ".baklz4": ".bak",
}


class _IndexReportRecorder(DiagnosticCollector):
    """Keeps what an index scan emits, for a member stream to emit later.

    Nothing is counted, logged or called back here: the member stream that uses the
    scan emits each report into the reader's collector instead. An emit that must
    raise (``escalate_as``) is not deferred; it goes through as usual. The replay
    passes no member and the stream module's logger, so an emit that names a member
    is refused here rather than silently losing its attachment.
    """

    def __init__(self) -> None:
        super().__init__()
        self.reports: list[IndexReport] = []

    @override
    def emit(
        self,
        *,
        code: DiagnosticCode,
        message: str,
        context: DiagnosticContext,
        member: ArchiveMember | None = None,
        attach_to_member: bool = False,
        logger: logging.Logger | None = None,
        escalate_as: Callable[..., BaseException] | None = None,
        escalate_kwargs: dict[str, object] | None = None,
        checkpoint: Callable[[], None] | None = None,
    ) -> Diagnostic:
        if escalate_as is not None:
            return super().emit(
                code=code,
                message=message,
                context=context,
                member=member,
                attach_to_member=attach_to_member,
                logger=logger,
                escalate_as=escalate_as,
                escalate_kwargs=escalate_kwargs,
                checkpoint=checkpoint,
            )
        assert member is None and not attach_to_member, (
            "an index scan's deferred report cannot name a member"
        )
        assert checkpoint is None, "an index scan's deferred report takes no checkpoint"
        self.reports.append(IndexReport(code, message, context))
        return Diagnostic(
            occurrence_id=new_occurrence_id(),
            code=code,
            message=message,
            context=context,
        )


def _stream_compression(
    stream: StreamFormat,
) -> tuple[CompressionMethod, ...]:
    """The one member's ``compression``: the method a ZIP or 7z member compressed the
    same way lists. Empty for a stream no ``CompressionAlgorithm`` member names
    (uu, base64, a plugin codec): ``UNKNOWN`` means a method archivey
    cannot decode, and these decode."""
    method = stream_methods().get(stream)
    return () if method is None else (CompressionMethod(method),)


def _infer_member_name(archive_name: str | None) -> str:
    """Infer the single member's name from the source filename.

    A known compressor extension is stripped (``notes.txt.gz`` gives ``notes.txt``),
    a one-word suffix in ``_SUFFIX_REPLACEMENTS`` is swapped (``a.tgz`` gives
    ``a.tar``), and any other name gets ``.uncompressed`` appended. With no usable
    source name (a pipe, a nameless stream) the member is called ``data``. The full
    table, edge cases included, is in ``dev-docs/formats/single-file.md``, Member name
    rules.
    """
    return infer_member_name_from_archive(
        archive_name,
        strip_suffixes=_compression_exts() - _SUFFIX_REPLACEMENTS.keys(),
        replace_suffixes=_SUFFIX_REPLACEMENTS,
    )


class SingleFileReader(BaseArchiveReader):
    """Presents one standalone compressed stream as a one-member archive.

    Source shapes at open:

    - Path → reopen per ``open()`` (independent FDs; concurrent opens stay isolated)
    - Seekable stream → :class:`SharedSource` views from position 0
    - Non-seekable → one pending stream; first open consumes it

    A seekable source is validated by :meth:`_validate_at_open`, which ``open_archive``
    calls after setting format provenance: it decodes one byte, so a source that is not
    the claimed codec raises from ``open_archive`` rather than the first ``read``. A
    non-seekable source is validated the same way, on a copy, when detection's peek
    already holds all of it; otherwise not until that read.
    """

    _MEMBER_LIST_UPFRONT = True

    def __init__(
        self,
        source: ArchiveSource,
        format: ArchiveFormat,
        streaming: bool,
        passwords: _PasswordCandidates | None,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
    ) -> None:
        # password rejection is central: open_archive checks ReadBackend.SUPPORTS_PASSWORD.
        super().__init__(
            format,
            streaming,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
        self._source = source
        # More than one only for a file cut into byte slices (``x.gz.part01`` …),
        # joined before this reader sees it.
        self._volume_count = source.volume_count
        chosen = config.formats._codec_for(format.stream)
        self._stream_codec = chosen or stream_codec_for_format(format.stream)
        self._codec = self._stream_codec.codec
        self._seekable = source.seekable()

        # A non-seekable source cannot be randomly accessed, and an accelerator
        # (rapidgzip) would fail at *open* on it: rapidgzip needs either a seekable
        # stream or a real OS fileno, and a non-seekable source offers neither (so it
        # raises StreamNotSeekableError). Keep the codec sequential for such a source
        # regardless of the archive's streaming flag. Declared seek demand
        # (MemberStreams.SEEKABLE) also gates accelerator AUTO resolution, which for the
        # DEFLATE family also takes a large sequential read from a seekable source.
        seek_declared = MemberStreams.SEEKABLE in member_streams
        # The codec stream is the whole file, so bytes after its end are reported.
        self._codec_config = replace(
            stream_config_from_archivey(
                self._config,
                streaming=self._streaming or not self._seekable,
                seekable=seek_declared and self._seekable,
                usage=self._usage,
            ),
            chosen_codec=chosen,
            report_trailing_data=True,
            source_origin=source.payload_origin,
        )

        # Metadata probes answer a different question than member streams, so they get
        # their own config. `seekable_members` declares what the caller wants to do with
        # the *member stream*; the xz index and lzip trailer are bounded backward peeks
        # that hand nobody a stream, so reading them is decided by the source's shape.
        # Gating them on the declaration would make the same .xz report size=None on a
        # plain open and its real size with the flag: a capability flag must not change
        # metadata. Accelerators stay OFF: a probe reads no member data, so an
        # accelerator's startup cost buys nothing the native index does not already have.
        self._metadata_config = replace(
            without_accelerators(
                stream_config_from_archivey(
                    self._config,
                    streaming=False,
                    seekable=self._seekable,
                    usage=self._usage,
                )
            ),
            source_origin=source.payload_origin,
        )

        # The compressed-source header, read at most once and cached (only the gzip metadata
        # hook needs it; codecs without header metadata never trigger a read). See _peek_header.
        self._header_cache: bytes | None = None
        # The xz index scan made for ``member.size``, kept for the member streams when
        # they build an index (see _probe_decompressed_size). It lives as long as the
        # reader, whether or not a stream ever seeks, and holds at most MAX_SEEK_POINTS
        # points (xz.md §6).
        self._seek_index: PrebuiltIndex | None = None
        self._member = self._build_member(archive_name)

        # Concurrent/re-entrant member open:
        # - Path source: each open hands the path to the codec (independent FD).
        #   Concurrent opens are naturally isolated — same shape as ZIP path.
        # - Seekable stream: SharedSource.view(0) + a fresh codec per open, so interleaved
        #   opens never clobber the single shared handle position.
        # - Non-seekable: one forward pass; a second open fails loudly once consumed.
        self._shared: SharedSource | None = None
        self._pending_parts: MemberStreamParts | None = None
        if self._seekable and (source.codec_path is None or self._measure):
            # A stream source always shares its one handle, handing out views. A path
            # source normally hands the path to the codec (independent FDs) and shares
            # only under measurement, so the source's seeks are visible, and while
            # ``on_source_read`` reports its reads (``codec_path`` is then ``None``).
            self._shared = SharedSource(
                source,
                wrap_handle=self._seek_handle_wrapper(),
                refuse_reentry=refuse_reentered_read,
            )
        if not self._seekable:
            # Non-seekable: validation probes a copy when detection's peek holds the
            # whole source, else waits for the first read (see _validate_at_open).
            self._pending_parts = self._open_codec_parts()
        # Salvage mode: the later segments of a damaged stream, listed as members.
        self._segments = self._segment_members(archive_name)
        if self._segments is not None:
            # The listing decodes the stream to find them.
            self._MEMBER_LIST_UPFRONT = False

    def _segment_members(self, archive_name: str | None) -> SegmentMembers | None:
        """What lists the later segments in salvage mode, or ``None`` without salvage.
        Also ``None``, with ``SALVAGE_UNAVAILABLE``, for a codec that has no segment
        search and for a reader that only goes forward (an archive nested in one)."""
        state = self._salvage_mode
        if not state.enabled:
            return None
        # The search decodes with archivey's own codec, not one the caller chose.
        chosen = self._codec_config.chosen_codec is not None
        codec = None if chosen else segment_codec(self._codec)
        forward_only = self._streaming or not self._seekable
        if codec is None or forward_only:
            state.enabled = False
            if not state.repeat:
                emit_salvage_unavailable(
                    self._diagnostics_collector,
                    archive_name=archive_name,
                    format_name=self._format.display_name,
                    reason=(
                        "no_salvage_search" if codec is None else "forward_only_reader"
                    ),
                )
            return None
        shared = self._shared
        if shared is None:
            # A path source shares one handle here, which the search and every segment
            # read; the default member keeps its own.
            assert self._source is not None  # always set in __init__
            shared = SharedSource(
                self._source,
                wrap_handle=self._seek_handle_wrapper(),
                refuse_reentry=refuse_reentered_read,
            )
        elif self._trusted_source_size() is None:
            # One count of what every decode reads, the live ratio's denominator.
            shared = SharedSource(
                self._wrap_compressed_input(shared.view(0)),
                refuse_reentry=refuse_reentered_read,
            )
        return SegmentMembers(
            self,
            self._codec,
            codec,
            shared,
            self._codec_config,
            _IndexReportRecorder(),
        )

    @override
    def _validate_at_open(self) -> None:
        """Decode one byte, so a source that is not the claimed codec fails at open.

        Constructing a codec stream checks nothing, because every codec checks its header
        on the first read. One byte is the whole guarantee; a corrupt tail still fails on
        read. An empty result is a valid empty stream: each decoder raises on input too
        short to hold its own header. The probe stream is not cached; every
        ``_open_member`` builds a fresh one. The error names no member, since nobody asked
        for one yet.

        ``UnsupportedFeatureError`` is left to the read: the file is the claimed
        codec's, and can be listed.

        A non-seekable source is probed only when detection's peek already holds all of
        it (``ArchiveSource.held_rest``): the probe then decodes a copy, and the pass
        the first ``open_member`` hands out reads nothing less. So a short damaged
        stream from a pipe fails at open as it does from a file. Otherwise the read
        would consume a byte of the one pass, so the stream still fails on that read.

        The probe decodes with the standard library: rapidgzip runs in a child process,
        and one byte does not pay for starting one (about 30 ms) that the member read then
        starts again. An ``ON`` accelerator is still resolved here, without starting
        anything (``StreamCodec.check_accelerator``), so rapidgzip absent or no child
        process possible fails at open. ``AUTO`` is left to the read, which resolves it
        against the config the registry prepares.

        The probe reaches the end of an empty stream, and does not report the bytes
        after it: the member read does.
        """
        held: bytes | None = None
        if not self._seekable:
            assert self._source is not None  # always set in __init__
            held = self._source.held_rest()
            if held is None:
                return
        try:
            self._probe_first_byte(held)
        except UnsupportedFeatureError as exc:
            # The codec knows the file and cannot decode it. What the header says is
            # still worth a listing, and the read raises the same error.
            if from_source_callback(exc):
                raise
            if self._segments is not None:
                self._segments.forget_watch()
        except CorruptionError as exc:
            segments = self._segments
            if segments is None or from_source_callback(exc):
                raise
            if self._starts_with_magic():
                segments.damaged_start(exc)
            elif self._salvage_mode.lost_start:
                segments.find_lost_start(exc)
            else:
                raise
        else:
            if self._segments is not None:
                self._segments.forget_watch()

    def _starts_with_magic(self) -> bool:
        """Whether the source starts as the codec's streams do, so the open's error is
        damage to the first unit and not a lost start."""
        magics = self._stream_codec.magic
        header = self._peek_header(max(m.offset + len(m.magic) for m in magics))
        return any(header.startswith(m.magic, m.offset) for m in magics)

    def _probe_first_byte(self, held: bytes | None) -> None:
        """Decode one byte with the standard library (:meth:`_validate_at_open`)."""
        # Inside probe_streams an error raises where the decoder meets it: no bytes
        # handed back before it and no second decode to find them, so damage at the
        # start fails the open here. The one-byte read asks the decoder for one byte.
        with (
            probe_streams(),
            self._member_stream(
                self._open_codec_parts(
                    attribute_member=False,
                    accelerated=False,
                    report_trailing_data=False,
                    held=None if held is None else io.BytesIO(held),
                    watched=True,
                )
            ) as probe,
        ):
            probe.read(1)

    def _build_member(self, archive_name: str | None) -> ArchiveMember:
        member = ArchiveMember(
            type=MemberType.FILE,
            name=_infer_member_name(archive_name),
            raw_name=None,
            size=None,  # filled per-codec below where cheaply known
            compressed_size=self._probe_compressed_size(),
            modified=None,
            compression=_stream_compression(self._format.stream),
        )
        # Per-codec metadata extraction lives on the codec object (gzip FNAME/mtime, xz/lzip
        # decompressed size); the reader stays codec-agnostic and just supplies the
        # source-reading hooks the extractor may need (the base method is a no-op).
        context = self._metadata_context()
        registered = None
        if self._codec_config.chosen_codec is not None:
            # A chosen codec decodes; what the file records stays known without it.
            default = stream_codec_for_format(self._format.stream)
            if default.available(self._metadata_config.excluded_libraries):
                registered = default
        source_name = archive_file_name(archive_name)
        name = self._stream_codec.member_name(context, source_name)
        if name is None and registered is not None:
            name = registered.replaced_member_name(context, source_name)
        if name is not None:
            member.name = name
        if registered is not None:
            # The chosen codec's own ``stored_metadata`` comes after, so what it reads
            # wins.
            registered.extract_replaced_metadata(context, member)
        self._stream_codec.extract_metadata(context, member)
        # The data's own checks, which no listing field records: a codec that checks
        # every byte, or one whose frames may each carry a check.
        codec = self._stream_codec
        member._listing_checksum = codec.checks_content or codec.checks_frames
        # A size the format does not record comes from the first clean full read
        # (``_open_codec_parts``). An LZMA Alone header declares the size of its own
        # stream alone, and no other header says whether one follows, so that read
        # settles a listed size too.
        member._size_unread = member.size is None or self._codec is Codec.LZMA_ALONE
        return member

    # --- metadata helpers ----------------------------------------------------------------

    def _metadata_context(self) -> MetadataContext:
        return MetadataContext(
            peek_header=self._peek_header,
            probe_decompressed_size=self._probe_decompressed_size,
            probe_lzip_index=self._probe_lzip_index,
            peek_trailer=self._peek_trailer,
        )

    def _peek_trailer(self, length: int) -> bytes | None:
        """The last ``length`` bytes of the compressed source, or ``None``.

        ``None`` for a source shorter than ``length`` and wherever
        :meth:`_try_on_seekable_source` declines: a pipe, a member stream whose seek
        may re-decode, a read that fails.
        """

        def tail(f: BinaryIO) -> bytes | None:
            # One seek. A source shorter than ``length`` raises ``ValueError`` (some
            # streams) or ``OSError`` (a file; ``_try_on_seekable_source`` catches it),
            # or clamps to 0 and reads short (``BytesIO``): every path gives ``None``.
            try:
                f.seek(-length, io.SEEK_END)
            except ValueError:
                return None
            data = f.read(length)
            return data if len(data) == length else None

        return self._try_on_seekable_source(tail)

    def _peek_header(self, length: int) -> bytes:
        """The first ``length`` bytes of the compressed source, read once and cached.

        The first call (or one needing more than is cached) reads the source a single time;
        later calls serve from the cache without re-opening or re-seeking. For a non-seekable
        source this reuses the prefix detection already buffered in the source's replay
        prefix; for a path it opens a fresh handle; for a seekable stream it reads and rewinds
        once.
        """
        if self._header_cache is None or len(self._header_cache) < length:
            self._header_cache = self._read_source_prefix(length)
        return self._header_cache[:length]

    def _on_seekable_source(self, fn: Callable[[BinaryIO], _T | None]) -> _T | None:
        """Run ``fn`` on a seekable handle over the source; restore stream position.

        Path sources get a fresh FD; a path is always seekable here, because
        ``ArchiveSource.for_path`` clears ``path`` for a FIFO, device or socket. Seekable
        streams are passed through with the caller's position restored afterward.
        Non-seekable sources return ``None`` without calling ``fn`` (never forces a decode
        pass). ``OSError`` propagates. Under measurement the handle counts its seeks.
        """
        src = self._source
        assert src is not None
        # ``codec_path``: while ``on_source_read`` reports reads, they go through the
        # source (the seekable branch below).
        if src.codec_path is not None:
            with open(src.codec_path, "rb") as f:
                return fn(self._track_source_seeks(f))
        if not src.seekable():
            return None
        pos = src.tell()
        # The seek counter owns what it wraps, so under measurement it gets a non-owning
        # view: wrapping the source itself would close it when the probe drops the wrapper.
        handle = SlicingStream(src, start=0) if self._measure else src
        try:
            return fn(self._track_source_seeks(handle))
        finally:
            src.seek(pos)

    def _try_on_seekable_source(self, fn: Callable[[BinaryIO], _T | None]) -> _T | None:
        """:meth:`_on_seekable_source` for a metadata probe that reads the source's tail.

        ``OSError`` gives ``None``. So does a source whose seek may re-decode
        (``seeks_to_end_are_cheap``): the xz index and the lzip trailer sit at the end, and
        on a member that decompresses, reaching them decompresses the whole member, then
        the restore decompresses it again. A stored ZIP entry or an uncompressed TAR member, whose
        seek is a slice of its archive, is probed like a file. Those probes only fill
        metadata (``size``, the lzip CRC-32, ``gzip.isize``); the decoder still checks
        its own index and trailers on read.
        """
        src = self._source
        assert src is not None  # always set in __init__
        if not seeks_to_end_are_cheap(src):
            return None
        try:
            return self._on_seekable_source(fn)
        except OSError as exc:
            if from_source_callback(exc):
                raise
            return None

    def _probe_compressed_size(self) -> int | None:
        """Byte length of the compressed source, when it is cheap to learn.

        A member stream from another archive (``seek_is_expensive``) reports its
        advertised ``size`` (``ArchiveSource.size_hint``), seekable or not: that is the
        length its container's header declares, and the outer archive's
        ``seekable_members`` must not change metadata. On any other seekable source, its
        cheap size comes first: a path's ``stat``, a ``BytesIO``'s buffer, a ``size``
        attribute. Without one, one ``SEEK_END`` answers, so the same bytes report the
        same size from a path, a ``BytesIO`` or an unrecognized seekable stream. A member
        stream with no advertised length reports ``None``: a seek to its end may
        decompress the whole member. A caller's non-seekable stream reports ``None`` too,
        even when it has a ``size`` attribute. A missing path raises ``OSError`` inside
        ``_on_seekable_source``, and ``_try_on_seekable_source`` turns it into ``None``.

        What separates the pipe from the seekable caller stream is seekability, not
        trust: both carry an unchecked ``size`` claim, and the seekable one's is
        reported. On a pipe there is no ``SEEK_END`` to answer, so it reports ``None``.
        The value is not only metadata. Two extraction ratio guards divide by a source
        length: the per-member guard by ``compressed_size``, and the archive-wide guard
        by ``BaseArchiveReader.compressed_source_size`` (``_trusted_source_size``). Both
        follow this rule, so a pipe's ``size`` claim reaches neither, and the live byte
        counter stays. Nothing here checks a
        member stream's declared length, and a ``SEEK_END`` could not do better: a TAR
        member stream answers it from the same declared length. A ZIP member that holds
        fewer bytes than it declares is refused with ``TruncatedError`` only after its
        payload is decoded, so for a nested archive ``max_extracted_bytes`` is the bound
        that holds (``dev-docs/topics/extraction.md`` §6).

        The absolute ``SEEK_END`` is the member's length, not the handle's, because the
        source reaching a reader is already normalized to begin at offset 0 — a caller
        stream handed in at its current ``tell()`` arrives here sliced (and its size hint
        is rebased with it). Worth stating: read locally, ``seek(0, SEEK_END)`` on a
        "passed through" caller stream looks like it would over-report by the start
        offset.
        """
        src = self._source
        assert src is not None  # always set in __init__
        if not src.seekable():
            # No ``SEEK_END`` here to measure the end, so only a declared length can
            # answer. A member stream's is its container's header (``seek_is_expensive``
            # is true when the source borrows an ``ArchiveStream``, and for a standard-
            # library decompressing file object, which has no cheap size, so its hint
            # is ``None``; a joined set with one is seekable and never reaches here). A
            # caller's pipe reports ``None`` even with a ``size`` attribute.
            return src.size_hint if src.seek_is_expensive else None
        if src.size_hint is not None:
            return src.size_hint
        # ``_try_on_seekable_source`` gives ``None`` unless the seek is cheap.
        return self._try_on_seekable_source(lambda f: f.seek(0, io.SEEK_END))

    def _read_source_prefix(self, length: int) -> bytes:
        src = self._source
        assert src is not None  # always set in __init__
        if src.path is None and not src.seekable():
            return src.peek(length)

        def read(f: BinaryIO) -> bytes:
            # open_archive normalizes the origin (a mid-positioned stream is rebased so
            # tell() == 0 at the archive's first byte), so 0 is the archive start.
            f.seek(0)
            return read_exact(f, length)

        data = self._on_seekable_source(read)
        assert data is not None  # the source is a path or seekable
        return data

    def _remote_with_earlier_streams(self, f: BinaryIO, size: int) -> bool:
        """Whether a remote source holds more than one xz stream or lzip member.

        On a remote source (an fsspec ``OpenFile``) the index walk that gives the size
        reads one step per stream, each a range request past the planner's window, so
        the open reads only the last stream's footer and index (or the last member's
        trailer) and stops when an earlier stream exists. The listing then reports no
        size, and a seek walks the rest when it needs it (maintainer ruling,
        2026-11-08: lazy for multi-stream files, remote only). A local file keeps the
        whole walk.

        xz stream padding (zeros after the last stream) has no length limit, and
        the scan back over it reads every byte, so on a remote source a padded file
        would cost about three times its size to list. When the last
        :data:`_TAIL_PEEK` bytes are all zeros the answer is "cannot tell", treated
        as here: no size, no walk. The forward decoder still checks the padding on
        read.
        """
        src = self._source
        if src is None or not src.remote_sources:
            return False
        # The tail is a run of its own, placed by its end, so the read does not
        # read through from the head and drop the head's window, and a later walk
        # steps back from it (design D2 rules 3, 5 and 6).
        peek = min(size, _TAIL_PEEK)
        src.will_read(max(0, size - _TAIL_HINT), size)
        try:
            if self._codec is Codec.XZ:
                if size > peek:
                    f.seek(size - peek)
                    if not f.read(peek).strip(b"\0"):
                        return True
                return not last_stream_is_the_whole_file(f, size)
            if self._codec is Codec.LZIP:
                return not last_member_is_the_whole_file(f, size)
        except ArchiveyError:
            # The full probe meets the same damage and answers ``None`` itself.
            return False
        return False

    def _probe_lzip_index(self) -> tuple[int, int] | None:
        """Decompressed size + combined CRC-32 from one seekable lzip index scan.

        The source has to be seekable, and its seek has to be cheap. It does not have to
        be a path, and does not need the caller's ``seekable_members`` declaration:
        ``_try_on_seekable_source`` gives the probe a handle either way, and returns
        ``None`` for a non-seekable source or one whose seek may re-decode. Returns
        ``None`` when the index is unavailable or corrupt.
        """
        if self._codec is not Codec.LZIP:
            return None

        def probe(f: BinaryIO) -> tuple[int, int] | None:
            size = f.seek(0, io.SEEK_END)
            if size < 26:  # header(6) + trailer(20)
                return None
            if self._remote_with_earlier_streams(f, size):
                return None
            try:
                return peek_index_summary(f, size)
            except ArchiveyError:
                return None

        return self._try_on_seekable_source(probe)

    def _probe_decompressed_size(self) -> int | None:
        """Decompressed size from the stream index/trailer, when cheaply available.

        Needs a seekable source whose seek is cheap. It does not have to be a path, and
        does not need the caller's ``seekable_members`` declaration:
        ``_try_on_seekable_source`` opens a fresh handle for a path, returns ``None`` for
        a source whose seek may re-decode, and restores a caller stream's position
        afterwards; ``_metadata_config`` asks the codec for its index because the
        *source* can seek. The codec is opened over a non-owning :class:`SlicingStream`
        view, so closing the probe's decompressor never closes a stream the caller owns.
        """

        # Not the reader's collector: a degraded index is not reported at open. This
        # asks a metadata question and answers size=None when the index is unreadable.
        # The member stream reports the index into the reader's collector when a caller
        # seeks; reporting here too would count one file twice, and under STRICT would
        # refuse the open for a caller who never seeks.
        #
        # When member streams build an index (``seekable_members`` on a seekable
        # source), the scan is kept for them: each one uses it in place of its own scan
        # and emits the reports recorded here. A crafted file of many tiny xz streams
        # makes the scan expensive, so it runs once. Otherwise a degraded index goes to
        # resolve_collector's throwaway (a WARNING line and nothing else).
        # A codec the caller chose makes its own index.
        keep = self._codec_config.seekable and self._codec_config.chosen_codec is None
        recorder = _IndexReportRecorder() if keep else None
        config = replace(self._metadata_config, collector=recorder)

        def probe(f: BinaryIO) -> int | None:
            if self._remote_with_earlier_streams(f, f.seek(0, io.SEEK_END)):
                return None
            try:
                backend = resolve_codec(self._codec, config)
                stream = backend.open(SlicingStream(f, start=0))
            except (ArchiveyError, OSError, ValueError) as exc:
                if from_source_callback(exc):
                    raise
                return None
            try:
                if not isinstance(stream, DecompressorStream):
                    return None
                if recorder is None:
                    return stream.try_get_size()
                scanned = stream.scan_index()
                if scanned is None:
                    return None
                points, size = scanned
                self._seek_index = PrebuiltIndex(
                    tuple(points), size, tuple(recorder.reports)
                )
                return size
            finally:
                stream.close()

        return self._try_on_seekable_source(probe)

    # --- reader hooks --------------------------------------------------------------------

    @override
    def _iter_members(self) -> Iterator[ArchiveMember]:
        if self._segments is not None:
            yield from self._segments.members(self._member)
        else:
            yield self._member

    @override
    def _pass_reads_through_walk(self) -> bool:
        # In salvage mode the listing decodes the data to find the next segment, so a
        # pass shares its decode with the listing.
        return self._segments is not None

    @override
    def _open_member_in_walk(self, member: ArchiveMember) -> MemberStreamParts:
        return self._open_salvaged(member, watched=True)

    def _open_salvaged(
        self, member: ArchiveMember, *, watched: bool
    ) -> MemberStreamParts:
        """The data of a member the salvage listing gave. ``watched``: the walk learns
        from the read where the member's segment ends."""
        segments = self._segments
        assert segments is not None
        segment = member._raw
        if not isinstance(segment, StreamSegment):
            return self._open_codec_parts(watched=watched)
        return self._member_parts(
            segments.open(segment, member.name, watched=watched),
            member.name,
            size=member.size,
            verify_member=member if member.size is None else None,
            fill_size=member.size is None,
        )

    def _open_codec_parts(
        self,
        *,
        attribute_member: bool = True,
        accelerated: bool = True,
        held: BinaryIO | None = None,
        report_trailing_data: bool = True,
        watched: bool = False,
    ) -> MemberStreamParts:
        """Open a fresh decompression stream over the source, as the member's parts.

        ``attribute_member=False`` leaves ``member_name`` off errors the stream raises, for
        the open-time probe that no caller asked for. ``accelerated=False`` decodes with
        the standard library whatever ``use_rapidgzip`` / ``use_indexed_bzip2`` say.

        A seekable stream source goes through a whole-source ``SharedSource`` view so
        concurrent / re-entrant opens never clobber the shared handle's position. A path
        source is passed through as a path (the codec opens an independent handle — the
        same concurrent-open shape as ZIP path-source), except under measurement, where it
        shares one handle too so its seeks stay visible. A non-seekable source is read
        once, forward-only. ``watched``: in salvage mode, the listing learns from this
        read where the first segment ends. ``held`` replaces the source with a copy of
        the bytes the source still holds, for the open-time probe of a non-seekable
        source.
        ``report_trailing_data=False`` leaves the data after the stream to the member's
        own reads to report, for the probe, which can reach the end of an empty stream.
        """
        member_name = self._member.name if attribute_member else None
        watch = (
            self._segments.watch(None)
            if watched and self._segments is not None
            else None
        )

        def stamp(exc: ArchiveyError) -> None:
            self._stamp_error_context(exc, member_name)
            if watch is not None:
                watch.note(exc)

        src = self._source
        assert src is not None  # always set in __init__
        codec_source: str | BinaryIO
        # _wrap_compressed_input counts the compressed bytes the codec pulls whenever the
        # source has no trusted size (``_trusted_source_size``), so the live ratio guard
        # has a denominator. A path
        # source always has a cheap ``stat`` size, so the path branch needs none.
        if held is not None:
            codec_source = held
        elif self._shared is not None and self._segments is not None:
            codec_source = self._segments.input()
        elif self._shared is not None:
            # Whole-source view + fresh codec per open (no per-member byte range for a
            # single-file archive). The view is non-owning; the SharedSource outlives it.
            codec_source = self._wrap_compressed_input(self._shared.view(0))
        elif src.path is not None:
            codec_source = str(src.path)
        else:
            codec_source = self._codec_input(src)
        config = self._codec_config
        if not accelerated:
            # Still fail where the accelerated open would fail before decoding (ON with
            # rapidgzip absent, or no child process possible), so the error stays at open.
            try:
                self._stream_codec.check_accelerator(codec_source, config)
            except ArchiveyError as exc:
                stamp(exc)
                raise
            config = without_accelerators(config)
        if not report_trailing_data:
            config = replace(config, report_trailing_data=False)
        if self._seek_index is not None:
            config = replace(config, seek_index=self._seek_index)
        raw = open_codec_stream(
            self._codec,
            codec_source,
            config=config,
            stamp=stamp,
            collector=self._diagnostics_collector,
        )
        if watch is not None:
            watch.attach(raw)
        # The parts carry the reader's diagnostic collector/operation id. The handle
        # that serves them collapses the codec's own ArchiveStream into itself. A
        # member with no recorded size takes the length of the first read from the
        # start to the end that skips no byte; the open-time probe is no such read. So
        # does one whose size is not final (``_size_unread``), and until then the handle
        # answers ``size`` from the codec.
        member = self._member
        size = None if member._size_unread else member.size
        fill = attribute_member and size is None
        return self._member_parts(
            raw,
            member_name,
            size=size,
            verify_member=member if fill else None,
            fill_size=fill,
        )

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        if self._segments is not None:
            with self._translated_errors(member.name):
                return self._open_salvaged(member, watched=False)
        if self._seekable:
            # Reentrant: every open builds a fresh codec (path → independent FD; stream →
            # SharedSource view). No per-open scratch on self. A codec can read the source
            # as it opens (gzip's length field), so a closed source can show here.
            with self._translated_errors(member.name):
                return self._open_codec_parts()

        # Non-seekable: serve the one-shot stream opened at init; a second open fails loudly.
        if self._pending_parts is not None:
            parts = self._pending_parts
            self._pending_parts = None
            return parts
        err = StreamNotSeekableError(
            "Cannot open this member again: the source is non-seekable and its "
            "single decompression pass has already been consumed. Buffer the "
            "source to disk or a BytesIO to re-read it.",
        )
        self._stamp_error_context(err, member.name)
        raise err

    @override
    def _get_archive_info(self) -> ArchiveInfo:
        salvaging = self._segments is not None
        cost = CostReceipt(
            # Exactly one member, except in salvage mode, where finding a later
            # segment decodes the stream.
            listing_cost=(
                ListingCost.REQUIRES_DECOMPRESSION if salvaging else ListingCost.INDEXED
            ),
            access_cost=AccessCost.DIRECT,  # one member -> no solid-block dependency
            stream_capability=(
                StreamCapability.SEEKABLE
                if self._seekable
                else StreamCapability.FORWARD_ONLY
            ),
            solid_block_count=None,
        )
        return ArchiveInfo(
            format=self._format,
            format_version=None,
            is_solid=False,
            member_count=None if salvaging else 1,
            comment=None,
            is_encrypted=False,
            is_multivolume=self._volume_count > 1,
            cost=cost,
        )

    @override
    def _close_archive(self) -> None:
        # Close an unserved non-seekable pending stream. The SharedSource is deliberately
        # NOT closed: it owns nothing (only stream sources are wrapped, and the caller
        # owns those), and marking it closed would poison still-open member streams —
        # which are the caller's to close and, over the rapidgzip accelerator, ABORT the
        # process if their source dies underneath them (rapidgzip 0.16 raised C++
        # std::invalid_argument through terminate() when a Python-file callback raised —
        # on read, close, and the GC-time guard alike; 0.17 raises on Linux instead; see
        # dev-docs/known-issues.md and rapidgzip_child's docstring). Reads
        # after the *caller* closes their source surface as a typed error via the
        # ArchiveStream closed-handle mapping (stdlib codec paths).
        if self._pending_parts is not None:
            self._pending_parts.inner.close()
            self._pending_parts = None


class SingleFileBackend(ReadBackend):
    """One backend serving every standalone single-file compressor.

    It declares no format list: the registry makes ``(RAW_STREAM, <stream>)`` for
    each single-file codec when asked (``RAW_STREAMS``), and the detector reads the
    magic, extensions and content probes from the codecs too, so adding a standalone
    codec is a single ``StreamCodec`` subclass, or a ``register_codec()`` call (see
    ``dev-docs/formats/single-file.md`` and ``dev-docs/topics/detection.md``).
    """

    FORMATS: tuple[ArchiveFormat, ...] = ()
    RAW_STREAMS = True
    # A compressed stream decodes front-to-back, so open_pipe() works on a
    # non-seekable source. Random access always needs a seekable source.
    SUPPORTS_STREAMING_NON_SEEKABLE = True
    # For the codecs with a segment search; the reader reports the others itself.
    SUPPORTS_SALVAGE = True

    @override
    def open_read(
        self,
        source: ArchiveSource,
        format: ArchiveFormat,
        streaming: bool,
        passwords: _PasswordCandidates | None,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
        start_offset: int = 0,
        end_offset: int | None = None,
        program_resources: ProgramResources | None = None,
    ) -> SingleFileReader:
        # A stream behind a ``#!`` script starts past it (detection's payload offset).
        open_at_script_payload(
            source, start_offset, format, archive_name, end_offset, program_resources
        )
        # `format` is the resolved single-file format (from detection or the caller); its
        # stream codec is exactly what to decompress with — no re-inspection needed.
        return SingleFileReader(
            source,
            format,
            streaming,
            passwords,
            encoding,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
