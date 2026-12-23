"""Internal views of :class:`ArchiveyConfig` and the limits it carries.

:class:`StreamConfig` is the stream layer's view of the config. The decoder-memory
checks and :class:`KeyDerivationBudget` enforce :class:`~archivey.config.DecoderLimits`
for the backends.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, TypeVar, cast

from archivey.config import (
    DEFAULT_ARCHIVEY_CONFIG,
    AcceleratorMode,
    ArchiveyConfig,
    DecoderLimits,
    PartialDataRecovery,
    ProcessIsolation,
)
from archivey.exceptions import ResourceLimitError
from archivey.internal.excluded_libraries import NO_EXCLUSIONS
from archivey.internal.overrides import override
from archivey.types import CompressionAlgorithm, OptionalLibrary

if TYPE_CHECKING:
    from collections.abc import Iterable

    from archivey.internal.diagnostics_collector import DiagnosticCollector
    from archivey.internal.resource_usage import ResourceUsageRecorder
    from archivey.internal.streams.codecs.isolated import Natives
    from archivey.internal.streams.decompressor_stream import PrebuiltIndex

# Only the names other modules import from here. ``ArchiveyConfig`` and
# ``DEFAULT_ARCHIVEY_CONFIG`` are imported for use below, not re-exported —
# callers take those from ``archivey.config``.
__all__ = [
    "DEFAULT_STREAM_CONFIG",
    "AcceleratorMode",
    "DecoderLimits",
    "KeyDerivationBudget",
    "ProcessIsolation",
    "StreamConfig",
    "check_decoder_memory",
    "decoder_cap_error",
    "decoder_cap_refusal",
    "methods_off",
    "probe_lzma_dictionary",
    "stream_config_from_archivey",
    "without_accelerators",
]


@dataclass(frozen=True)
class StreamConfig:
    """Options that influence how compressed streams are opened.

    Usually built from the caller's :class:`~archivey.config.ArchiveyConfig` by
    :func:`stream_config_from_archivey`; detection and tests build one directly. It is
    copied per member or per probe with
    :func:`~archivey.internal.dataclass_copy.copy_with` or ``dataclasses.replace``.
    ``copy_with`` passes the fields by position, and keeps that fast path only while
    the constructor takes exactly the fields, in field order.

    ``collector``, ``seek_index`` and ``usage`` are left out of equality: none of them
    changes what the stream decodes. ``collector`` and ``usage`` say where reports and
    records go, and ``seek_index`` is a scan already made of the same source.
    """

    streaming: bool = False
    """The archive access mode, for backends that still need to know forward-only
    from random access."""

    seekable: bool = False
    """Declared seek demand (``MemberStreams.SEEKABLE``): accelerator ``AUTO``
    resolution and index construction key off it."""

    restart_points: bool = False
    """Record restart points (the decoder's seek index) without declaring seek demand:
    accelerator ``AUTO`` resolves as for a stream read once. A compressed TAR opened for
    random access sets it, because a member read after the listing seeks back into the
    decoded stream. See :attr:`records_restart_points`."""

    use_rapidgzip: AcceleratorMode = AcceleratorMode.AUTO
    """The caller's ``ArchiveyConfig.use_rapidgzip``: whether a gzip stream may go
    through rapidgzip (``AUTO`` applies the gates the size fields below feed)."""

    use_indexed_bzip2: AcceleratorMode = AcceleratorMode.AUTO
    """Whether a bzip2 stream may go through rapidgzip's bzip2 decoder: the caller's
    ``ArchiveyConfig.use_rapidgzip``, or the deprecated ``use_indexed_bzip2`` while it
    is set."""

    bzip2_setting: str = "use_rapidgzip"
    """The name of the caller's setting that :attr:`use_indexed_bzip2` came from, for
    the messages that tell the caller what to change."""

    compressed_input_size: int | None = None
    """The known compressed byte length of the source (path size, slice length, …),
    used by ``use_rapidgzip`` AUTO's minimum-size gate. ``None`` means unknown (AUTO
    keeps pre-threshold behaviour when truncation is also verifiable)."""

    expected_decompressed_size: int | None = None
    """A container-declared uncompressed length (ZIP central-dir size, …), used both to
    gate rapidgzip AUTO and to wrap the accelerator in a length-verifying stream."""

    gzip_isize_backstop: bool = False
    """Set when a seekable gzip source has a readable ISIZE trailer — enough for AUTO
    to select rapidgzip (whose 0.17 floor checks every trailer itself), but *not* a hard
    ``VerifyingStream`` bound (ISIZE is mod 2**32 and multi-member trailers only cover
    the last member)."""

    gzip_isize: int | None = None
    """The gzip ISIZE trailer's value (see ``gzip_isize_backstop``), which AUTO's ratio
    gate for a sequential read uses as an estimate of the decoded size and nothing
    else."""

    source_seekable: bool = False
    """Set by :func:`open_codec_stream` when the source is a path or a stream that can
    seek: a sequential read (no declared seek demand) can still go through an
    accelerator under AUTO, which needs a source it can seek. A reader may fill it
    first with the same value, as the ZIP reader does to save a copy per member."""

    source_is_file: bool = False
    """Set by the bzip2 codec (``Bzip2Codec.prepare_config``) when the source is a path
    or a byte range of a regular file (``file_region``), and only when its sequential
    rule would otherwise take the read: the accelerator reads such a source itself,
    and reads its input about twice."""

    decoder_limits: DecoderLimits = DecoderLimits()
    """The caller's :class:`~archivey.config.DecoderLimits`, carried down so a codec
    can refuse an archive-declared allocation before making it. It defaults to the
    public default rather than to "unlimited", because a :class:`StreamConfig` built
    directly (detection, tests) is still decoding a file someone else wrote."""

    process_isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES
    """The caller's :class:`~archivey.config.ProcessIsolation`: a codec builds its
    native decoder through :attr:`natives`, which that setting selects."""

    collector: DiagnosticCollector | None = field(default=None, compare=False)
    """The reader's (or ``open_stream``'s) diagnostic collector, so a codec stream that
    reports something itself — the xz, lzip and unix-compress ``SEEK_INDEX_DEGRADED``
    — reports it under the caller's policy and into ``reader.diagnostics``. ``None``
    falls back to
    :func:`~archivey.internal.diagnostics_collector.resolve_collector`'s throwaway."""

    report_trailing_data: bool = False
    """Set where the codec stream *is* the file — a bare compressed file, a compressed
    TAR, ``open_stream`` — so bytes after the stream's end are something the caller was
    given and not told about, and the stream codecs report them as
    ``ARCHIVE_TRAILING_DATA``."""

    probe_read_bound: int | None = None
    """Set only by a detection probe: the most decompressed bytes it reads from the
    stream. A codec whose decoder reserves a window the archive declares builds it no
    larger than that read needs (:func:`probe_lzma_dictionary` for the LZMA family;
    zstd, which cannot shrink a window, lowers ``window_log_max``). Past the bound the
    stream may end or fail, so the probe reads no further."""

    refuse_input_after_end: bool = False
    """Set by the ZIP and 7z readers, where the source is exactly one coder's
    compressed data, whose size the archive declares, so a byte the codec leaves after
    its end (a zero byte too) is input the member declares and does not use. It may
    hide a second payload, and 7-Zip reports it as a data error, so the codec raises
    ``DataAfterEndError`` (a ``CorruptionError``; DR-3). The 7z reader cuts a coder's
    input at its declared size first, so a 7z AES stage's block padding is not in it.
    Raw LZMA is container-only and refuses such bytes whatever the flag says."""

    seek_index: PrebuiltIndex | None = field(default=None, compare=False)
    """An xz index scan the single-file reader already made over this same source; the
    xz stream uses it in place of its own scan."""

    usage: ResourceUsageRecorder | None = field(default=None, compare=False)
    """The reader's :class:`~archivey.internal.resource_usage.ResourceUsageRecorder`:
    a codec passes it to :func:`check_decoder_memory`, which notes each declaration
    there. A detection probe builds its config without one, so a probe's sizes are
    never recorded."""

    redecode_before_damage: bool = True
    """Whether a decompressing stream decodes again to hand back the bytes before a
    decoder error: the caller's ``ArchiveyConfig.recover_partial_data`` is not ``OFF``
    (:func:`~archivey.internal.streams.decompressor_stream.redecoding_before_damage`). A
    container's own stream (a compressed TAR) sets it ``True`` whatever the caller
    says: one read of it can hold several whole members before the damage, which a
    lost decoder call would take with it."""

    excluded_libraries: frozenset[OptionalLibrary] = NO_EXCLUSIONS
    """The packages the caller's ``FormatPolicy`` turns off (``FormatPolicy._libraries_off``,
    from ``exclude_libraries`` and ``only_libraries``): a codec whose package it names
    opens as if the package were not installed."""

    excluded_methods: frozenset[CompressionAlgorithm] = frozenset()
    """The methods the caller's ``FormatPolicy.exclude`` lists (:func:`methods_off`).
    The policy refuses a member or a file whose method it names before a codec opens;
    this is for the methods a codec finds only in the data, such as the BCJ and Delta
    filters an xz block header declares, which the xz decoder refuses at the block."""

    source_origin: int = field(default=0, compare=False)
    """Where the codec's source starts in the file, for messages only. A stream found
    behind a ``#!`` script is decoded from a source rebased to its first byte
    (:meth:`~archivey.internal.source.ArchiveSource.start_at`); a codec adds this to
    every compressed offset it names in an error or a diagnostic, so the offset counts
    from the file's first byte as every other message's does. It is 0 for any other
    source. It changes no decode, so equality leaves it out."""

    bounded_unchecked_read: bool = False
    """Set where the reader takes at most a short start of the stream and decides
    nothing from bytes a block check would refuse: the ZIP forward pass, for a bit-3
    member nobody reads, decodes only as far as a link target or a reparse buffer can
    reach. bzip2 then hands out each byte as ``bz2`` makes it, instead of holding the
    block until its CRC passes, so a short read costs what it reads, not the whole
    block (up to 46.6 MB). A block that ends inside the read is still checked, and so
    is a stream that ends there. Other codecs hold nothing back and ignore it. Restart
    points are not kept."""

    child_stream: object | None = field(default=None, compare=False)
    """Under ``NATIVE_DECODERS``, an object that stands for the one stream this config
    decodes (``open_codec_stream`` sets it), so the decoder children of a file of many
    tiny units count them as one decoder (``decoder_child.MAX_DECODERS_PER_CHILD``)."""

    @property
    def natives(self) -> Natives:
        """The native decoders ``process_isolation`` selects: in a child process
        under ``NATIVE_DECODERS``, else in this one."""
        # Imported here: the codecs package imports this module.
        from archivey.internal.streams.codecs.isolated import natives_for

        return natives_for(self.process_isolation, self.child_stream)

    @property
    def records_restart_points(self) -> bool:
        """Whether the decoder records restart points: on declared seek demand
        (:attr:`seekable`) or when asked for them alone (:attr:`restart_points`)."""
        return self.seekable or self.restart_points


OptionsT = TypeVar("OptionsT")


def format_options_of(config: ArchiveyConfig, cls: type[OptionsT]) -> OptionsT:
    """The ``cls`` object in ``config.format_options``, or ``cls()`` when there is
    none: what a format's reader reads its settings from. The class must match
    exactly, as ``ArchiveyConfig`` keys its one-object-per-class rule on it."""
    for item in config.format_options:
        if type(item) is cls:
            return cast("OptionsT", item)
    return cls()


def stream_config_from_archivey(
    config: ArchiveyConfig,
    *,
    streaming: bool,
    seekable: bool = False,
    refuse_input_after_end: bool = False,
    usage: ResourceUsageRecorder | None = None,
) -> StreamConfig:
    """Derive the codec-layer view from the public config and declared seek demand."""
    return StreamConfig(
        usage=usage,
        streaming=streaming,
        seekable=seekable,
        refuse_input_after_end=refuse_input_after_end,
        use_rapidgzip=config.use_rapidgzip,
        use_indexed_bzip2=(
            config.use_rapidgzip
            if config.use_indexed_bzip2 is None
            else config.use_indexed_bzip2
        ),
        bzip2_setting=(
            "use_rapidgzip" if config.use_indexed_bzip2 is None else "use_indexed_bzip2"
        ),
        decoder_limits=config.decoder_limits,
        process_isolation=config.process_isolation,
        redecode_before_damage=(
            config.recover_partial_data is not PartialDataRecovery.OFF
        ),
        excluded_libraries=config.formats._libraries_off,
        excluded_methods=methods_off(config.formats.exclude),
    )


def methods_off(exclude: Iterable[object]) -> frozenset[CompressionAlgorithm]:
    """The :class:`~archivey.types.CompressionAlgorithm` entries of a ``FormatPolicy``'s
    ``exclude``."""
    return frozenset(e for e in exclude if isinstance(e, CompressionAlgorithm))


def without_accelerators(config: StreamConfig) -> StreamConfig:
    """``config`` decoding with the standard library, whatever its accelerators say.

    Every accelerator setting a ``StreamConfig`` has is listed here once, so a new one
    added here reaches every path that must not start a child.
    """
    return replace(
        config,
        use_rapidgzip=AcceleratorMode.OFF,
        use_indexed_bzip2=AcceleratorMode.OFF,
    )


DEFAULT_STREAM_CONFIG = stream_config_from_archivey(
    DEFAULT_ARCHIVEY_CONFIG, streaming=False, seekable=False
)


# liblzma's smallest dictionary: the LZMA specification has a decoder round a smaller
# declaration up to it, so a clamp below it would change nothing.
_LZMA_DICT_MIN = 4096
# Output a filter ahead of LZMA2 in an xz chain may ask of LZMA2 beyond what it hands
# on: a BCJ filter holds back the bytes that may start an instruction (liblzma's x86
# filter, at most 5). 64 covers that with margin. The test on a delta + x86 + LZMA2
# chain at an 8 KiB bound needs a match 4 bytes past the bound, and an allowance of 0
# fails it. Allowances of 1 to 3 pass that test too, but only because liblzma rounds a
# declared dictionary up to a multiple of 16 bytes; they do not show that 1 byte of
# lookahead is enough. Only the xz inner-TAR probe has such a chain today, and its
# 512-byte bound sits under the 4 KiB floor.
_LZMA_FILTER_LOOKAHEAD = 64


def probe_lzma_dictionary(declared: int, read_bound: int | None) -> int:
    """The LZMA dictionary to decode with when at most ``read_bound`` bytes are read.

    An LZMA or LZMA2 match refers back at most as far as the output already produced,
    so a dictionary as large as the output decodes it exactly as the declared one
    does: liblzma's decoder produces only what it is asked for, and a dictionary it
    never fills is only reserved. A detection probe reads a few KiB; the declaration
    is the archive's, up to 4 GiB, and liblzma reserves all of it when the decoder is
    built — under ``RLIMIT_AS`` or a strict commit limit that is a ``MemoryError``
    during detection. ``None`` (not a probe) keeps the declared size.
    """
    if read_bound is None:
        return declared
    return min(declared, max(read_bound + _LZMA_FILTER_LOOKAHEAD, _LZMA_DICT_MIN))


def probe_dictionary_origin(declared: int) -> str:
    """``check_decoder_memory``'s ``counted_from`` for a probe's clamped dictionary."""
    return (
        f"the {declared}-byte dictionary the header declares, cut to what the "
        "detection probe reads"
    )


# The attribute a ``ResourceLimitError`` carries when the caller's
# ``max_decoder_memory`` refused the decoder: ``(cap, needed)``. A private attribute
# rather than a subclass, so the caller still sees the public type; it lives in the
# instance ``__dict__``, which pickling keeps (``ArchiveyError.__reduce__``), so a
# refusal from a decoder child arrives with it.
_CAP_REFUSAL_ATTR = "_archivey_decoder_cap_refusal"


def decoder_cap_error(
    message: str, *, cap: int, needed: int | None
) -> ResourceLimitError:
    """A ``ResourceLimitError`` that says the caller's ``max_decoder_memory`` refused.

    ``cap`` is the caller's ``max_decoder_memory``. ``needed`` is what the decoder
    would have reserved, or ``None`` when the decoder only says it is over the cap (a
    zstd window). Raised where the cap, and not a probe's own ceiling or a missing
    resource, is what refused: :func:`check_decoder_memory`, and libzstd's window
    refusal under the cap. Detection reads it back with :func:`decoder_cap_refusal`
    to report ``DETECTION_DECODER_LIMITED`` with the numbers.
    """
    error = ResourceLimitError(message)
    setattr(error, _CAP_REFUSAL_ATTR, (cap, needed))
    return error


def decoder_cap_refusal(exc: BaseException) -> tuple[int, int | None] | None:
    """``(cap, needed)`` when ``exc`` came from :func:`decoder_cap_error`, else ``None``."""
    refusal: tuple[int, int | None] | None = getattr(exc, _CAP_REFUSAL_ATTR, None)
    return refusal


def check_decoder_memory(
    declared: int,
    *,
    limits: DecoderLimits,
    what: str,
    counted_from: str | None = None,
    usage: ResourceUsageRecorder | None = None,
) -> None:
    """Refuse an archive-declared decoder allocation above ``max_decoder_memory``.

    ``usage`` is the reader's recorder; the declaration is noted there before the
    comparison, so a refused one is recorded at its full size.

    ``declared`` is the number the *archive* asked for: read out of a header field,
    not a measurement of anything, and not bounded by the file's own size. Or, when
    ``counted_from`` is given, a count the caller derived from header fields. ``what``
    names the field or count for the message, so a caller who raised the cap on
    purpose can tell which archive is asking and for how much.

    ``counted_from`` names the header values a derived count comes from, as a phrase
    ("the 4294967296-byte dictionary member 'a' declares"). RAR is the caller: it
    counts a dictionary only up to the unpacked bytes the read decodes, and the
    dictionary can be another member's. The message then says the count is
    counted, and from what, so it does not present the count as the number a header
    holds.

    Callers run this before the decoder object is constructed, because the
    allocation it guards is made inside a C extension, and what a refused native
    allocation does differs by extension. pyppmd 1.3.1's failure path was unsound —
    measured, ``Ppmd7Decoder(6, 0xFFFFFFFF)`` under a 2 GiB ``RLIMIT_AS`` aborted on
    ``double free or corruption`` with SIGABRT, leaving nothing to catch (1.3.3
    raises ``MemoryError``, measured 2026-12-20). liblzma
    does return ``MemoryError`` when the reservation itself fails, but a reservation
    that succeeds is the worse case there: the dictionary is touched as output is
    written, so a 151 KB stream declaring 4 GiB holds 1.1 GiB resident after
    producing 1 GiB of zeros, where the same stream declaring 1 MiB holds 59 MB.

    Lives here rather than in ``codecs/`` so the xz and lzip decoders, which the
    codec modules import, can call it without an import cycle.
    """
    if usage is not None:
        usage.note_decoder_memory(declared, what)
    cap = limits.max_decoder_memory
    if cap is None or declared <= cap:
        return
    if counted_from is None:
        detail, numbers = f"{what} declares {declared} bytes", "this number"
    else:
        detail = f"{what} is {declared} bytes, counted from {counted_from}"
        numbers = "these numbers"
    raise decoder_cap_error(
        f"Decoder limit reached: max_decoder_memory={cap} "
        f"({detail}). The archive chose {numbers}; "
        "raise DecoderLimits.max_decoder_memory if the archive is trusted.",
        cap=cap,
        needed=declared,
    )


class KeyDerivationBudget:
    """The rounds of archive-declared key derivation one open archive may still run.

    One per reader, built from its :class:`~archivey.config.DecoderLimits` and shared
    by every key cache the reader holds. A cache calls :meth:`spend` on a miss,
    immediately before the derivation, so a hit costs nothing and the refusal lands
    before the work starts, which is the only place it helps: the derivation runs in
    ``hashlib`` with the GIL released and cannot be interrupted.

    ``spend`` is locked so two threads opening members at once cannot both pass the
    check on the same remaining budget. The derivation itself runs outside the lock.
    """

    __slots__ = ("_cap", "_lock", "_spent")

    def __init__(self, limits: DecoderLimits = DecoderLimits()) -> None:
        self._cap = limits.max_key_derivation_rounds
        self._spent = 0
        self._lock = threading.Lock()

    @override
    def __repr__(self) -> str:
        return f"<KeyDerivationBudget: {self._spent} of {self._cap} rounds spent>"

    @property
    def spent(self) -> int:
        """Rounds charged so far."""
        return self._spent

    def spend(self, rounds: int, *, what: str) -> None:
        """Charge ``rounds`` to the budget, or raise before the derivation runs.

        ``what`` names the scheme for the message, for example
        ``"RAR5 key derivation"``.
        """
        with self._lock:
            total = self._spent + rounds
            if self._cap is not None and total > self._cap:
                raise ResourceLimitError(
                    f"Decoder limit reached: max_key_derivation_rounds={self._cap} "
                    f"({what} at {rounds} rounds would bring this archive's total "
                    f"to {total}). The archive chose the cost and the number of "
                    f"keys; raise DecoderLimits.max_key_derivation_rounds if the "
                    f"archive is trusted."
                )
            self._spent = total
