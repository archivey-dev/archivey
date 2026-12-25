"""Public configuration types for archivey: :class:`ArchiveyConfig` and its parts.

A caller builds one :class:`ArchiveyConfig` and passes it as ``config=`` to the
functions that open, detect or report on archives: :func:`~archivey.open_archive`,
:func:`~archivey.open_stream`, :func:`~archivey.detect_format`,
:func:`~archivey.format_availability` and :func:`~archivey.core.list_supported_formats`. Its
fields are grouped into the limit classes here (:class:`ExtractionLimits`,
:class:`ListingLimits`, :class:`DecoderLimits`, :class:`SpoolLimits`,
:class:`SalvageLimits`), the enums that pick an accelerator, an external program, or
which decoders run in a child process (:class:`AcceleratorMode`,
:class:`RarDecompressor`, :class:`ProcessIsolation`), and policies defined in their own
modules (diagnostics, formats, detection budget). Every field is checked when the config
is built, so a wrong value fails at the caller's line rather than deep inside a read.
This module also holds the password types.
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import warnings
from collections.abc import Callable, Sequence
from dataclasses import KW_ONLY, dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

from archivey.detection_cost import (
    BALANCED_BUDGET,
    DetectionBudget,
    DetectionBudgetPreset,
    DetectionBudgetPresetStr,
)
from archivey.diagnostics import DiagnosticPolicy, OnDiagnostic
from archivey.exceptions import _UsageTypeError, _UsageValueError
from archivey.format_policy import FormatPolicy
from archivey.internal.arg_checks import (
    check_bool,
    check_callable,
    check_encoding,
    check_instance,
    check_limit,
    check_limit_fields,
)
from archivey.internal.config_copy import CallbackFromCall, copying_config
from archivey.internal.enum_args import coerce_enum
from archivey.terminal import quoted
from archivey.types import ArchiveMember, OptionalLibrary


class AcceleratorMode(Enum):
    """Whether to use an optional accelerator that decodes a codec in parallel.

    Seeking works without it, from archivey's own restart points; the accelerator's
    index makes it faster."""

    AUTO = "auto"
    """Use it when seekable streams were asked for (``seekable_members=True`` on
    ``open_archive``, ``seekable=True`` on ``open_stream``), or for gzip, zlib and raw
    deflate on Linux and macOS a large sequential read (below), its package is installed,
    and the compressed input is known to be large enough to pay for it:
    :data:`RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE` for gzip, zlib and raw deflate, and
    :data:`INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE` for bzip2. An input of unknown size
    counts as large enough. For gzip, zlib and raw deflate the decompressed size must
    also be known, so that a truncated stream cannot be read short without an error.
    Also for gzip, zlib and raw deflate, on Linux and macOS, a read with no seeking asked
    for uses it when the source can seek, the compressed input is known to be at least
    :data:`RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE`, and the data compresses 3:1 or less, since
    rapidgzip decodes in parallel. Otherwise the standard library decodes the stream."""
    ON = "on"
    """Always use it. Raises :class:`~archivey.PackageNotInstalledError` when its
    package is not installed."""
    OFF = "off"
    """Never use it. The standard library decodes the stream. Set ``use_rapidgzip`` to
    this when results must not depend on the machine."""

    def enabled_for(
        self,
        *,
        seekable: bool,
        available: bool,
        input_size: int | None = None,
        min_size: int | None = None,
    ) -> bool:
        """Resolve the tri-state to "use the accelerator?".

        ``ON`` always returns ``True`` (the caller checks availability and raises
        ``PackageNotInstalledError`` if the package is missing — the user asked for it
        explicitly; ``min_size`` is ignored). ``AUTO`` enables it only when ``seekable``
        is true and the package is available, so a missing package falls back silently.
        ``seekable`` is the demand for the accelerator: declared seeking, or a large
        sequential read judged worth it (``_sequential_read_pays`` in
        ``codecs/rapidgzip_select.py`` for the DEFLATE family,
        ``_bzip2_sequential_read_pays`` in ``codecs/bzip2_codec.py``). When ``min_size``
        is set and ``input_size`` is known and strictly below that threshold, ``AUTO``
        also falls back (tiny members do not repay per-stream accelerator setup).
        Unknown ``input_size`` keeps the pre-threshold AUTO behaviour.
        """
        check_bool(seekable, call="AcceleratorMode.enabled_for(seekable=…)")
        check_bool(available, call="AcceleratorMode.enabled_for(available=…)")
        if self is AcceleratorMode.OFF:
            return False
        if self is AcceleratorMode.ON:
            return True
        # AUTO: only pay for the accelerator when there is demand for it (above).
        if not (available and seekable):
            return False
        return not (
            min_size is not None and input_size is not None and input_size < min_size
        )


# The string spellings of ``AcceleratorMode``, which ``ArchiveyConfig`` takes for
# ``use_rapidgzip`` (and the deprecated ``use_indexed_bzip2``), so a type checker flags
# a bad one at the call. Deliberately narrower than what ``internal.enum_args``
# accepts: coercion also takes the member *name* and ignores case, and a literal can
# express neither. Keep it beside the enum: ``tests/test_enum_arguments.py`` fails if
# the two drift. The same holds for ``ProcessIsolationStr`` and ``RarDecompressorStr``
# below.
AcceleratorModeStr = Literal["auto", "on", "off"]


class ProcessIsolation(Enum):
    """Which native decoders run in a child process, where a crash on hostile input
    costs the member being read instead of the caller's process.

    A decoder in a child process whose process crashes raises
    :class:`~archivey.CorruptionError`; one killed from outside raises
    :class:`~archivey.exceptions.ResourceUnavailableError` (SIGKILL, most often the
    out-of-memory killer) or :class:`~archivey.exceptions.ReadError`. Checksums and AES
    decryption always run in the caller's process, and no setting bounds how long a
    decoder takes.
    """

    KNOWN_CRASHES = "known_crashes"
    """The default: only the decoders seen to crash on some input run in a child
    process: rapidgzip (``use_rapidgzip``), pyppmd (every PPMd
    member, unless archivey-speedups is installed and decodes it, in the caller's
    process) and libbzip3 (every ``.bz3`` file, a young library with memory-safety fixes
    in its 2023 releases). Every other decoder runs in the caller's process. Processes
    are reused for later decoders. Measured on one Linux machine
    (``scripts/investigations/bench_process_isolation.py``), each pyppmd decoder costs
    about 1.4 to 2 ms more than in-process: a non-solid 7z of 1024 PPMd members of 4 KiB
    took about twice as long. A ZIP member or a non-solid 7z member has a decoder of its
    own. A solid PPMd folder is one decoder for all its members: it pays that once, and
    about 0.1 to 0.35 ms for each 4 KiB member read from it; the decoded bytes cross
    between processes on top of that, at the copying cost ``NATIVE_DECODERS`` gives for
    single streams. Where no child process can be started, a PPMd member pyppmd would
    decode or a ``.bz3`` file raises
    :class:`~archivey.exceptions.ResourceUnavailableError` and rapidgzip
    under ``AUTO`` falls back to the standard library."""
    NATIVE_DECODERS = "native_decoders"
    """Every native decoder runs in a child process: zlib, bz2, lzma, zstd, lz4, brotli,
    inflate64, pyppmd, libbzip3, rapidgzip and compress-utils, including the trial
    decodes format detection runs. LZO without compress-utils decodes in Python, in the
    caller's process.

    Each open decoder has a process of its own, and processes are reused for later
    decoders. Measured on one Linux machine
    (``scripts/investigations/bench_process_isolation.py``), a single stream (1 to 64
    MiB for gzip and zstd, 1 to 16 MiB for bzip2 and xz) took about 1.05 to 1.5 times as
    long for bzip2, 1.1 to 1.6 times for xz, 1.4 to 2 times for gzip and deflate, and 2
    to 6 times for zstd, mostly copying data between processes. Each decoder also costs
    about 0.6 to 1 ms (ZIP deflate and non-solid 7z LZMA2 members), and a PPMd decoder
    about 1.4 to 2 ms, as under ``KNOWN_CRASHES``; an archive of many small members pays
    mostly that. A solid 7z folder is one decoder, plus about 0.1 to 0.3 ms for each 4
    KiB member read from it, with the copying of larger members on top. An idle process
    holds about 9 MB. Where no child process can be started (a frozen application,
    archivey imported from a zip, a refused spawn), opening a decoder raises
    :class:`~archivey.exceptions.ResourceUnavailableError`; nothing is decoded in the caller's
    process."""
    NONE = "none"
    """No child process at all: every decoder runs in the caller's process.

    Not recommended for archives you do not trust: rapidgzip, pyppmd and libbzip3 are
    isolated by default because they crash the process on some input or may, and here a
    crash takes the caller with it. It suits trusted files where speed matters, tests,
    and environments that cannot start processes. PPMd members and ``.bz3`` files decode
    in-process, and rapidgzip is not used: ``use_rapidgzip`` under ``AUTO`` uses the
    standard library, and ``ON`` is refused with
    :class:`~archivey.ArchiveyUsageError` when the config is built."""


# The string spellings of ``ProcessIsolation``, for ``process_isolation``.
ProcessIsolationStr = Literal[
    "known_crashes", "known-crashes", "native_decoders", "native-decoders", "none"
]


class RarDecompressor(Enum):
    """Which external program decompresses RAR member data.

    The native parser lists a RAR archive without either program, except for a
    compressed RAR 1.5-4 comment, which the selected program decodes (without it the
    comment is ``None``). Otherwise one of them is needed only to read a compressed
    member, or an encrypted one archivey does not decrypt itself. Stored members are read
    directly; a stored, encrypted member in one part is decrypted by archivey (AES, RAR
    2.9 and later) when ``cryptography`` is installed, and by the program otherwise.

    With ``UNRAR`` or ``UNAR``, archivey never changes from one program to the other.
    """

    UNRAR = "unrar"
    """RARLAB ``unrar`` 6.0 or later (or the RARLAB ``rar`` writer). It reads every RAR
    archive, including encrypted ones."""
    UNAR = "unar"
    """``unar`` 1.10 or later, from The Unarchiver's XADMaster library. It is free
    software, and ``brew install unar`` installs it on macOS.

    It is not a full substitute: archivey refuses, before ``unar`` runs, every read that
    ``unar`` is known to get wrong. A password is passed on ``unar``'s command line,
    where other local users can see it while it runs. Selecting ``UNAR`` when ``unar``
    is not installed raises :class:`~archivey.PackageNotInstalledError`, even when
    ``unrar`` is available."""
    AUTO = "auto"
    """The default: ``unrar`` when a usable one is on ``PATH``, otherwise ``unar``.

    The choice is made once per opened archive, when it is opened, and holds for every
    read of it: a read that ``unar`` refuses is not retried with ``unrar``, and a read that
    ``unrar`` refuses is not retried with ``unar``.

    With neither installed, a read raises :class:`~archivey.PackageNotInstalledError`
    naming ``unrar``. On a machine with ``unar`` and no RARLAB program, a password is
    passed on ``unar``'s command line; select ``UNRAR`` to rule that out."""
    NONE = "none"
    """No program at all, for a caller who does not want ``unrar`` or ``unar`` run on
    its archives.

    Opening and listing work as with the others, and so does reading a stored
    (uncompressed) member that is not encrypted, also when it is split across volumes or
    sits in a solid archive, and one that is encrypted, in one part, with
    ``cryptography`` installed. A compressed member, an encrypted one split across
    volumes, or a split one with a volume missing, raises
    :class:`~archivey.UnsupportedFeatureError` before anything runs. A stored, encrypted
    member in one part raises :class:`~archivey.PackageNotInstalledError` naming
    ``cryptography`` when that package is missing. A compressed RAR 1.5-4 comment is
    ``None``. The ``format_availability()`` query answers for ``AUTO`` whatever this
    setting is, and still runs the ``unrar`` identification probe; pass it
    ``check_programs=False`` to avoid that."""


# The string spellings of ``RarDecompressor``, for ``rar_decompressor``.
RarDecompressorStr = Literal["unrar", "unar", "auto", "none"]


class PartialDataRecovery(Enum):
    """Which bytes a read hands back when it meets damage, for
    :attr:`ArchiveyConfig.recover_partial_data`.

    Every level raises the same error for the same damage, and the next read after the
    bytes it hands back raises it: only the bytes that come back first differ.
    """

    OFF = "off"
    """No extra work for the bytes before damage. A read that meets damaged compressed
    data raises, and the bytes the failing decoder step gave before it are lost; the
    bytes the read's earlier steps gave still come back, as do the bytes the in-house
    decoders (``.Z``, lzop, the old ZIP methods) and bzip3 return before an error at no
    extra cost. On a pipe a gzip, zlib or deflate decoder does not copy its state before
    each step. Use it when a damaged member is thrown away whole anyway."""
    BEFORE_DAMAGE = "before_damage"
    """The default: a read with a size that meets damaged compressed data returns every
    byte the decoder gives before it, and the next read raises. Finding those bytes
    means decompressing that part again, from the last point the stream can restart at,
    so it costs a second decode on damaged data, and on a source that cannot seek a
    gzip, zlib or deflate decoder copies its state before each step.

    A read that meets a failed checksum or size check (a CRC that does not match, a
    member longer than its declared size) raises and returns none of its bytes."""
    ALL = "all"
    """As ``BEFORE_DAMAGE``, and a read that meets a failed checksum or size check also
    returns its bytes: the next read raises the check's error. Reading such a member to
    its end then gives every byte the decoder produced, the bytes that fail the check
    included. For a caller who keeps what it can of a damaged member and still wants
    to hear that it failed. A caller that stops once it has the member's size, or
    after one ``read()`` to the end, without reading again, never sees the error; keep
    reading until a read returns ``b""`` or raises. :meth:`ArchiveReader.read
    <archivey.ArchiveReader.read>` does, so it raises at every level."""


# The string spellings of ``PartialDataRecovery``, for ``recover_partial_data``.
PartialDataRecoveryStr = Literal["off", "before_damage", "before-damage", "all"]


# Minimum known compressed input size (bytes) before ``use_rapidgzip`` AUTO selects
# rapidgzip for a DEFLATE-family stream (gzip / zlib / raw deflate). ``ON`` ignores
# this; unknown size keeps pre-threshold AUTO.
#
# rapidgzip runs in a child process, so each accelerated stream pays about 45 ms to
# start the child and open the stream, and a full read then saves about 3.4 ms per MB of
# compressed input against the stdlib
# (``scripts/investigations/bench_rapidgzip_child.py``). So the child breaks even near
# 13 MB compressed, and below that the stdlib is faster; 16 MiB keeps AUTO on the side
# where rapidgzip pays for itself. A caller that seeks backward a lot gains from
# rapidgzip's index sooner, and can set ``ON``. See the rapidgzip-deflate-child-process
# design note.
RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE: int = 16 * 1024 * 1024

# Minimum known compressed input size (bytes) before ``use_rapidgzip`` AUTO selects
# rapidgzip's bzip2 decoder. ``ON`` ignores this; unknown size keeps pre-threshold AUTO.
#
# The bzip2 decoder runs in a child process too, so each accelerated stream pays about
# 45 ms to start the child. The standard library decodes bzip2 slowly, so the child pays
# for itself much sooner than for DEFLATE: a full read broke even near 0.6 MiB
# compressed with 4 cores, and near 2 MiB with one
# (``scripts/investigations/bench_bzip2_child.py``). 1 MiB sits between the two. A
# caller that seeks backward a lot gains from the index sooner, and can set ``ON``. The
# same threshold gates a large sequential read on two or more CPUs, where the parallel
# decoder pays more (``_bzip2_sequential_read_pays`` in ``codecs/bzip2_codec.py``).
INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE: int = 1024 * 1024


# How many decompressed bytes a backward seek must re-decode before
# STREAM_REWIND_REDECOMPRESSES reports it: target offset minus the nearest preceding
# seek point, measured at seek time.
#
# ABSOLUTE, NOT RELATIVE, and the counterexample is why. A relative rule ("you re-decoded
# more than the distance you jumped") sounds like it captures disproportionate work, but
# on a 1 GB single-block .xz, seeking from the end back to 900 MB re-decodes 900 MB while
# jumping only ~100 MB — a 0.11x ratio, under any sane relative threshold. Relative goes
# quietest exactly where the absolute cost is highest. The caller cares about wall time,
# which tracks bytes re-decoded.
#
# Below about a megabyte of re-decoding, the work is not worth a caller's attention.
REWIND_REDECODE_WARN_BYTES: int = 1 * 1024 * 1024


@dataclass(frozen=True)
class ExtractionLimits:
    """Decompression-bomb limits for extraction.

    Applied by :meth:`~archivey.ForwardArchiveReader.extract_all`.

    ``None`` on a field disables that guard. :attr:`UNLIMITED` sets every field to
    ``None``.

    The decompression ratio is :attr:`DecoderLimits.max_ratio`, which holds every
    decode, reads and listing included.
    """

    max_extracted_bytes: int | None = 2 * 2**30
    """Most bytes one extraction may write in total, across every member. 2 GiB.

    Bytes copied rather than decoded count too: a hard link written as a copy because
    it crosses a device boundary or goes past the filesystem's link-count limit. Only
    the link-count copies also count toward the archive-wide ``max_ratio``, so this is
    the one guard that bounds a cross-device copy.
    Crossing it stops the whole extraction, even under ``on_problem="continue"``.
    """

    # Keyword-only, so a second positional argument raises rather than setting an
    # entry cap the caller may not have meant.
    _: KW_ONLY
    max_entries: int | None = 262_144
    """Most entries one extraction may create: files, directories and links.

    Crossing it stops the whole extraction, even under ``on_problem="continue"``.

    It also bounds, separately, how many times one extraction rechecks a symlink
    because a later member changed a path the link resolves through. Only a hostile
    archive comes near it, and crossing it stops the extraction the same way. ``None``
    removes both bounds, so a hostile archive can then make the rechecks take time
    quadratic in its size.
    """

    UNLIMITED: ClassVar[ExtractionLimits]

    def __post_init__(self) -> None:
        # allow_none and allow_float come from the field annotations.
        check_limit_fields(self, cls="ExtractionLimits")


ExtractionLimits.UNLIMITED = ExtractionLimits(
    max_extracted_bytes=None,
    max_entries=None,
)


@dataclass(frozen=True)
class ListingLimits:
    """Caps on the member listing a reader builds and keeps.

    Applied from the reader's open :attr:`ArchiveyConfig.listing_limits` for its lifetime.
    ``None`` on a field disables that guard. :attr:`UNLIMITED` disables both.
    Every call that lists members enforces them, in both access modes: ``members()``,
    ``members_report()``, ``stream_members()``, ``for member in reader`` and
    ``extract_all``. Each raises :class:`~archivey.exceptions.ResourceLimitError` at
    the member that crosses a cap.
    ZIP, 7z, RAR and ISO apply ``max_members`` at parse (ZIP at open, or as it reads
    the directory when the end record understates the count), 7z and RAR weigh the
    names and comments their headers hold against ``max_metadata_bytes`` (RAR's
    compressed RAR 1.5-4 comments by declared or packed size, whichever is larger,
    before decoding them), and ISO the directories and Rock Ridge continuation areas of
    its ISO 9660 and Joliet trees and the UDF descriptors and File Entries, and XAR
    applies ``max_members`` and weighs its
    table of contents' size and every path it builds there against
    ``max_metadata_bytes``, so ``open_archive`` raises. A ZIP read from a
    stream that cannot seek has no directory to read at open: its pass charges
    ``max_members`` on each local header as it yields the member, and again on the
    directory's entries after the last member, and weighs the directory's text
    against ``max_metadata_bytes`` as it arrives. A ZIP file whose end record sits
    behind more than 64 KiB of trailing bytes is walked the same way at open, which
    charges ``max_members`` on each local header.
    ISO counts the UDF tree it parses against ``max_members`` too, one per UDF name,
    whether or not ``members()`` lists UDF: an image whose UDF tree has more names than
    its ISO 9660 tree can be refused for the UDF tree. ISO counts members per tree but
    weighs bytes as one sum for the whole image, every tree together. ISO also weighs
    every full path of the UDF tree as it builds it at open, in a separate sum against
    ``max_metadata_bytes``, whether or not UDF is the listed tree. The listing weighs
    the same paths as member names, normalized (a ``.`` or empty segment dropped), so a
    UDF tree whose names that shortens can be refused at open although its listing would
    fit. RPM refuses a header that lists more files than ``max_members`` at open, before
    it builds the file list. makeself weighs its shell header against
    ``max_metadata_bytes`` as it reads it, at open, and refuses a header that lists more
    payloads than ``max_members``. TAR refuses, in every mode, an extended header (PAX
    or GNU long name) that declares more than is left of ``max_metadata_bytes``, before
    reading it. In salvage mode, a header the search found whose data the archive cannot
    hold (it runs past the end of a file, or a sparse map does not fit its member's
    data) is passed over as noise instead. While it parses a PAX header, TAR also
    charges 256 bytes for each distinct keyword, once: a repeated keyword does not count
    again. A Debian package holds its ``debian-binary``, ``DEBIAN/control`` and
    ``DEBIAN/md5sums`` whole, and refuses the one whose size takes their sum past
    ``max_metadata_bytes``, before reading it. It also counts against ``max_members``
    the path steps of the data tar's symlink resolutions that grow faster than the tar:
    every step inside a symlink target that a resolution follows, and every step of
    resolving again the symlinks that a later symlink moves. It refuses the package when
    they cross it. SquashFS walks the whole directory tree before it lists a member, and
    weighs the paths it finds, and the symlink targets it keeps for later, against
    ``max_metadata_bytes`` as it goes: a listing whose names and kept targets cross the
    limit raises before its first member. Other symlink targets are weighed as each
    member is made. For names that are valid UTF-8 or use a one-byte ``encoding``, the
    early weight is at most what the members weigh; a multibyte ``encoding`` such as
    UTF-16 can make it refuse a listing up to about twice before its members would.
    """

    max_members: int | None = 262_144
    """Most members a listing may hold.

    Each listed member costs about 1.5 KiB of memory (measured by
    ``scripts/investigations/measure_limit_costs.py``), so the default allows about 384
    MiB at open on 7z, RAR and ISO, where a tiny compressed header can declare that many
    members (ZIP checks the count too, but its directory costs about 46 bytes per
    entry). A current Linux kernel source tree has about 90 000 files, a third of the
    default; raise this for archives with more members, and lower it when opening
    untrusted archives on a server with less memory to spare.
    """

    max_metadata_bytes: int | None = 64 * 2**20
    """Weighted budget for the metadata a listing keeps across its members. 64 MiB.

    This is a safety weight that keeps a hostile archive from filling memory with its
    listing, not a memory cap: for a hard ceiling, set a memory limit on the process or
    container. It weighs the text and bytes the archive controls. A record that an
    archive can repeat without adding a member (a PAX keyword, a key of a dict nested in
    ``extra``, a ZIP extra field, a sparse map entry) also weighs a fixed amount per
    record, mostly the measured cost of the objects it keeps, rounded up. The weight
    leaves out the object overhead of ordinary text fields and the fixed cost of each
    member, about 1.5 KiB, whose total ``max_members`` bounds. So how the memory a
    listing holds compares with this weight depends on the format, the member count and
    the shape of the metadata: a ZIP of 1,000-byte names, for example, holds about
    1.7 bytes per byte weighed, its member objects included.

    Counts member names (and raw names), comments, link targets, owner and group names
    and the string or bytes values in ``extra``, plus the keys of a dict nested in it
    (such as TAR's PAX keywords) with 96 bytes more for each such text key, plus the
    archive comment. Each distinct PAX keyword also counts 256 bytes once while its header
    is parsed. The top-level ``extra`` keys are fixed per format and do not
    count. Non-ASCII text in these fields counts four bytes per character, so it is an
    upper bound on the text's size rather than an exact size. A TAR sparse member's
    map, which the listing keeps to read the member, counts 24 bytes per entry, and each
    ZIP extra field kept in ``extra["zip.extra_fields"]`` counts 72 bytes plus its data.
    A DMG's run tables, kept for the reader's life, weigh 256 bytes per table plus its
    name and 36 bytes per declared run, added to the members' weight from when the image
    is opened, so ``open_archive()`` can raise too.

    Some formats also hold a total of their own to this amount, for structures the
    listing does not weigh. ISO weighs the full UDF paths when the archive is opened, so
    ``open_archive()`` can refuse a deep UDF tree. A cabinet's block tables, read as
    members of each folder are first opened and kept for the reader's life, count 256
    bytes per data block, so opening a member can raise too.

    A ZIP read from a stream that cannot seek also keeps the data of each member
    short enough to be a symlink until its directory says which members are links.
    That data does not count here; the pass holds at most this many bytes of it,
    dropping the longest first. A link whose data was dropped is listed without its
    target and reports ``SYMLINK_TARGET_UNAVAILABLE``.

    An archive a format reads inside its own (``ReaderContext.open_nested``) counts
    toward the same total: what its reader keeps beyond the members it hands out is
    added while it reads, and its members count once, as the outer listing lists them.
    """

    max_decoded_bytes: int | None = 4 * 2**30
    """Most bytes one listing may decode. 4 GiB.

    Some archives can only be listed by decoding them: a ``.tar.gz`` (or any
    compressed TAR or cpio) is one compressed stream, and its member
    headers sit between the members' data, so listing it decodes all of it. A
    streaming ZIP decodes the start of each compressed member it passes over (up to
    about 4 KiB, in case the directory makes it a link), so it counts about 4 KiB a
    member. A solid 7z decodes its folder up to the last symlink whose target it reads
    (``read_link_targets``). That work happens on ``open_archive`` and the first
    listing call, before the caller has read anything, so this caps it. Each reader's
    listing counts from zero, and so does a walk started over after a failure; a reader
    keeps its listing, so listing again decodes nothing. The bytes a caller reads from
    a member do not count, only those the reader decodes on its own: the header read
    at open, the data a walk passes over to reach the next header, the link targets it
    reads. A 7z header stored compressed counts too, at open, and so does what a format
    plugin's reader says it decoded there.

    :attr:`DecoderLimits.max_ratio` already holds a listing's decode to a multiple of
    the archive's size; this is the absolute cap, for a large archive that compresses
    well. Detection has its own cap (:class:`~archivey.detection_cost.DetectionBudget`)
    and does not count here.
    """

    UNLIMITED: ClassVar[ListingLimits]

    def __post_init__(self) -> None:
        check_limit_fields(self, cls="ListingLimits")


ListingLimits.UNLIMITED = ListingLimits(
    max_members=None,
    max_metadata_bytes=None,
    max_decoded_bytes=None,
)


@dataclass(frozen=True)
class DecoderLimits:
    """Caps on what a decoder may allocate or compute because the *archive* said to.

    Several codecs size their working memory from a number in the archive's own
    header rather than from anything the caller chose: 7z PPMd var.H carries a
    32-bit window size, ZIP method 98 an 8-bit megabyte count, LZMA a 32-bit
    dictionary size. Those numbers are attacker-chosen, they are read before a
    single byte of member data is, and the allocation that follows is not
    proportional to the archive's size — a 153-byte 7z can ask for 4 GiB.

    **What is capped today:** both PPMd paths, and the LZMA dictionary size
    wherever an archive declares one — 7z LZMA and LZMA2, ZIP method 14, each xz
    block, ``.lzma`` and each lzip member — the window each zstd frame declares,
    on ``.zst``, ZIP method 93 and 7z, and twice the decoded size a mozlz4 header
    declares (the decode buffer and its copy), and the block size a ``.bz3`` header
    declares, at what libbzip3 allocates for it (about 10 times the block size). A ZIP
    Implode member that PKZIP 1.01 may have written is held whole to tell, only up to a
    quarter of the cap (and 8 MiB): a larger one is read as later versions wrote it.
    RAR's dictionary is checked too, before ``unrar`` or ``unar`` is started, at what
    that program allocates for it. ``unar`` writes to the whole declared dictionary, so
    the declared size counts. ``unrar`` writes to it only as output is produced, so the
    declared size counts only up to the unpacked bytes the read decodes: the member's
    own size, or in a solid archive the members up to and including it. The two decoders
    that allocate what the header says, pyppmd and liblzma, differ. A refused allocation
    inside pyppmd takes its process down (a child process unless ``process_isolation``
    is ``NONE``). liblzma does raise ``MemoryError`` when it cannot reserve the
    dictionary, but a reservation that succeeds is its real cost: the dictionary fills
    as output is written, so a 151 KB stream declaring 4 GiB held 1.1 GiB resident after
    producing 1 GiB, where the same stream declaring 1 MiB held 59 MB. The
    dictionary bounds how much of the output the decoder keeps, and the archive
    picks it.

    ``max_decoder_memory`` also caps the rapidgzip accelerator for gzip, zlib and raw
    DEFLATE, though no archive declares a size there. rapidgzip keeps whole decoded
    chunks in memory, so a 1 MB gzip file of zeros made it hold close to 1 GiB. Its
    child process is stopped when its memory grows past the cap, and the standard
    library reads the rest of the stream, so the result does not change; only the
    speed does. The child checks every millisecond and again before it answers each
    read, so the peak can pass the cap by what the decoder allocates between two
    checks: measured, about 17 MB on four cores. On a busy machine the timed check can
    wait for a processor, and then the check before the next read stops it. Where the
    platform does not report a process's peak memory, the child is not capped.

    The same shape holds for key derivation, which costs time rather than memory:
    RAR5 and 7z headers say how many hashing rounds turn a password into a key,
    and :attr:`max_key_derivation_rounds` caps their total over one open archive.

    The decompression ratio (:attr:`max_ratio`) is here for the same reason: the
    work a few compressed bytes can make a decoder do is paid on ``open()`` and
    ``read()`` as much as on ``extract_all()``. :class:`ExtractionLimits` keeps the
    caps on what an extraction writes, which only an extraction pays.

    Applied from the reader's open :attr:`ArchiveyConfig.decoder_limits` for its
    lifetime, as :class:`ListingLimits` is: the codec-layer view is built once
    when the reader is.

    ``None`` on a field disables that guard. :attr:`UNLIMITED` disables every one.

    Where an archive declares the size, exceeding a guard raises
    :class:`~archivey.exceptions.ResourceLimitError` *before* the allocation,
    which is the only place it can be raised in this process: the process has no
    recourse once the request is in the allocator's hands. The rapidgzip child is
    the exception: nothing declares its size, so its memory is measured after the
    allocation, in its own process, and going over the cap raises nothing to the
    caller. The child is stopped and the standard library continues the stream.

    **Detection is capped too.** Formats without magic (``.lzma``, and the
    compressed tar inside ``.tar.xz`` and its siblings) are recognised by
    decoding a small sample, and that decoder is held to
    :attr:`max_decoder_memory`. A probe builds its LZMA decoder with only the
    dictionary its sample needs (4 to 64 KiB, whatever the header declares),
    which decodes the sample to the same bytes, and the cap is checked against
    that dictionary, so a ``.tar.xz`` whose declared dictionary is over the cap
    is still found as one and then refused on open. A zstd window cannot be
    shrunk, so a frame whose window is over the cap (or over libzstd's default
    128 MiB, whatever the cap) is not looked inside: a ``.tar.zst`` is then
    reported as a bare ``.zst``, which the read refuses for the same window. When
    the cap is the reason, detection records the diagnostic
    ``DETECTION_DECODER_LIMITED``, which names it.

    Under a memory cap (a container limit, ``RLIMIT_AS``, a small machine) a
    refused native allocation does not always surface as ``MemoryError`` —
    pyppmd 1.3.1 died on ``double free or corruption`` and took the
    interpreter with it, so no ``try``/``except`` around the decode could contain
    it (1.3.3 raises ``MemoryError``, measured 2026-12-20).
    """

    max_decoder_memory: int | None = 2 * 2**30
    """Largest archive-declared working set a single decoder may allocate. 2 GiB.

    A 7z folder runs all its decoders at once (the stages of a coder chain, and a BCJ2
    folder's ``main``, ``call`` and ``jump`` branches), so when it has more than one,
    their LZMA dictionaries, PPMd memory sizes and zstd windows count together against
    it. A zstd window counts as the first frame declares it, when the zstd coder reads a
    packed stream directly. An LZMA Alone stream with a known size counts its dictionary
    twice, because archivey reads it with two decoders at once: liblzma cannot be
    trusted to read an end marker after a known size (before 5.2.6 never, and in every
    version measured not when a read boundary falls just before the marker).

    That number is a policy choice, not a limit of the format, so here
    is what it was chosen against. Measured on 7-Zip 23.01, a writer
    declares whatever ``-m0=PPMd:mem=…`` asked for, reduced for a small
    member to 16× its size rounded up to a power of two (floor 64 KiB).
    Its presets never ask for much: plain ``-m0=PPMd`` declares 16 MiB
    and ``-mx9`` 256 MiB, whatever the input. Reaching 2 GiB therefore
    takes an explicit ``mem=2g``, which cannot go above it at any member
    size; only ``mem=3g`` and ``mem=4g`` do. The field itself is
    32 bits, so a header may declare just under 4 GiB — and a 153-byte
    archive may declare it, which is the case the cap is really for,
    since asking costs an attacker nothing and it is read before any
    member data is.

    2 GiB is the last round value below that 32-bit ceiling, matching
    :attr:`ExtractionLimits.max_extracted_bytes`. It admits every
    archive 7-Zip's own presets write, by a factor of eight, and admits
    a deliberate ``mem=2g`` as well; it refuses the top of the field.
    Reading archives written with ``mem=3g`` or above means raising it
    or passing :attr:`UNLIMITED`.

    The LZMA dictionary sits further under it. xz Utils refuses to
    write a dictionary over 1.5 GiB, and its ``-9`` preset writes
    64 MiB whatever the input. 7-Zip 23.01 shrinks the dictionary it
    declares to about the member's size (4 KiB for a 25-byte member,
    7 MiB for 6.7 MB, 96 MiB for 100 MB, all asked for with
    ``-md=1536m``), so declaring more than 2 GiB takes a member over
    2 GiB *and* an explicit ``-md`` above 2g. lzip's field cannot say
    more than 512 MiB. The same number serves both codecs because it
    answers the same question, and xz and ``.lzma`` are checked through
    liblzma's own memory limit, which also counts about 64 KiB of the
    decoder's overhead; a 128 KiB allowance keeps a dictionary exactly
    at the cap readable there as on every other path.

    An archive a format reads inside its own (``ReaderContext.open_nested``) decodes
    while the outer archive's decoder runs, so the two share the cap: the inner
    archive's decoders get it less the largest working set the outer archive declared
    by the time the inner archive's first byte was decoded, and a refusal there names
    what was left.

    What the default is *not* is a promise about the machine. The cap
    bounds what an archive may ask for; whether an allocation succeeds
    is a property of the host, and the two are independent. A process
    with less headroom than the cap — a container under a memory limit,
    a small VM — gets nothing from the default: a declaration below
    2 GiB passes the guard, and the allocation that follows is the one
    that fails, which is the unsurvivable case described above. Such a
    process should set the cap under its own headroom, anchored on the
    limit it runs with rather than on anything 7-Zip writes. Code that
    opens files it did not choose — an upload endpoint, a mail scanner —
    wants the same move for a different reason: 256 MiB still takes
    everything the PPMd and LZMA presets produce."""

    max_key_derivation_rounds: int | None = 2**25
    """Total rounds of password-to-key derivation one open archive may run.
    ``2**25``.

    RAR5 and 7z let the archive choose how expensive a key is to derive:
    RAR5's ``kdf_count`` asks for ``2**kdf_count`` PBKDF2-HMAC-SHA256
    rounds, 7z's ``NumCyclesPower`` for ``2**cycles`` SHA-256 rounds, each
    up to ``2**24`` (a few seconds). Each derivation is capped already;
    this caps the sum. RAR5 salts each encryption record and 7z each
    folder, so an archive can make every member cost a fresh derivation,
    and a candidate password list multiplies that again. The work runs
    inside ``hashlib`` with the GIL released and cannot be interrupted,
    so what the caller sees is a process that stops responding.

    Rounds are counted as the archive declares them, per derivation that
    actually runs. A key the reader already derived for the same
    password and salt comes from its cache and costs nothing, and real
    writers reuse one salt across an archive (rar 7.00 writes one per
    archiving run, 7-Zip 23.01 writes none), so an ordinary archive
    spends one or two derivations whatever its size. Every candidate
    password that is tried counts, right or wrong. The RAR3 scheme,
    whose cost is fixed at ``2**18`` SHA-1 rounds, counts at that
    number; ZIP AES (a fixed 1000 rounds) is not counted.

    RAR5 charges one derivation per output it needs from a password:
    the PswCheck (``2**kdf_count + 32`` rounds), the checksum HashKey
    (``+ 16``) and, when archivey decrypts a stored member or the
    headers itself, the AES key (``+ 0``). A RAR5 read through
    ``unrar`` costs two derivations per password, a stored member three.

    ``2**25`` is about ten seconds of hashing: two 7z derivations at
    the ``2**24`` maximum, but not one maximum-cost RAR5 member, which
    needs two or three; 64 passwords at 7-Zip's ``2**19``; about 500 at
    rar's ``2**15``. Exceeding it raises
    :class:`~archivey.exceptions.ResourceLimitError` before the
    derivation that would cross it starts. Code that opens archives it
    did not choose may want ``2**24``, which still admits every
    archive the usual tools write."""

    max_ppmd_held_input: int | None = 16 * 2**20
    """Largest PPMd member, in compressed bytes, held and handed to the decoder whole.
    16 MiB.

    It applies where pyppmd is the decoder, in a child process unless
    ``process_isolation`` is ``ProcessIsolation.NONE``. archivey-speedups' decoder is
    fed in pieces and holds nothing. Fed whole, it is asked little after a corrupt
    member ends early, the state in which it can crash. Fed in pieces, it cannot tell a
    corrupt stream that ended from a valid one waiting for input. Holding costs memory
    in this process: the held input, and about as much again while it is copied. A
    larger member, and a ZIP member read from a stream that cannot seek with its sizes
    stored after its data, is fed in pieces. ``None`` holds every member whose size is
    known, at a memory cost that grows with the member."""

    max_ratio: float | None = 800.0
    """Largest decompressed-to-compressed ratio allowed. ``800.0``.

    Below Deflate's ceiling of about 1032:1 on purpose: zero-filled data deflates to
    between about 1003 and 1032:1, so with the limit there a gzip of zeros would pass
    or fail by a few bytes. At 800 it fails every time, as it does in every codec.

    Every decode of member data is held to it: ``open()``, ``read()``,
    ``stream_members()`` and ``extract_all``, and for a container inside a compression
    stream (a ``.tar.gz``, a format handler's ``.cpio.xz``) listing too, since listing
    one decodes all of it. The stream :func:`~archivey.open_stream` returns is held
    too, against the size of its source, by the archive-wide check alone. Two checks,
    each from the decoded output:

    - **Per member**, against the member's recorded compressed size. A member over it
      fails on its own: a read of it raises
      :class:`~archivey.exceptions.ResourceLimitError`, and an extraction under
      ``on_problem="continue"`` moves on. Where the format or access mode gives no
      compressed size, only the archive-wide check applies. Where the archive records
      both sizes, extraction refuses a member over it before writing any of it; a
      member's output never passes the size the archive records for it.
    - **Across the archive**, against the archive's size. Crossing it stops the
      extraction, or the reader's reads. Member reads count each member once, at the
      furthest any read of it reached. An extraction also counts the copies written
      when a file runs out of hard-link slots (1024 names on NTFS), since the archive's
      declared link count drives them.

    Neither check starts before :attr:`ratio_activation_threshold` bytes of output, and
    the archive-wide check on a source of unknown size, such as a pipe, not before
    :attr:`live_ratio_activation_threshold`. A read that crosses it raises without
    returning the bytes it decoded, and a ``read()`` of a whole member stops within a
    MiB of the limit instead of first holding all of it in memory.
    """

    ratio_activation_threshold: int = 5 * 2**20
    """Output bytes before :attr:`max_ratio` is checked. 5 MiB.

    Small members compress extremely well without being bombs, so the ratio is only
    judged once a member (or the archive, for the archive-wide check) has produced this
    much. The archive-wide check on a source of unknown size, such as a pipe, waits for
    :attr:`live_ratio_activation_threshold` as well. It cannot be ``None``; set
    :attr:`max_ratio` to ``None`` to turn the ratio guard off.
    """

    live_ratio_activation_threshold: int = 256 * 2**20
    """Output bytes before the archive-wide ratio is checked on a source of unknown size. 256 MiB.

    When the archive's size is not known up front, as for a ``.tar.gz`` read from a
    pipe, the archive-wide check divides the output by the compressed bytes read so
    far. An honest archive whose data starts with a long blank run, such as a disk
    image, looks like a bomb until the data after that run arrives: blank data
    compresses past 800:1. The same archive read from a file passes, because there
    the check divides by the whole file. So from such a source the archive-wide check
    waits for this much output, and a blank start shorter than this passes as it does
    from a file. Past it, the check still divides by the bytes read so far, so a longer
    blank start can still be refused; once a pipe has been read to its end, the two
    checks agree. A bomb read this way can produce this much before the check stops
    it; in an extraction, :attr:`ExtractionLimits.max_extracted_bytes` still bounds the
    total.
    Lower it to stop such a bomb sooner; raise it for piped archives with longer blank
    starts. A value below :attr:`ratio_activation_threshold` has no effect. It cannot be
    ``None``; set :attr:`max_ratio` to ``None`` to turn the ratio guard off.
    """

    max_nest_decoded_bytes: int | None = None
    """Most bytes a whole nest of archives may decode. ``None`` (the default): no cap.

    A nest is an archive's reader and every reader opened inside it, by a format
    (``ReaderContext.open_nested``) or by the caller with
    ``open_archive(..., parent=reader)``. This cap is a fixed work budget for one
    upload, whatever its size: every byte any reader of the nest decodes counts, on
    every thread, closed readers included. That covers member reads, extraction, the
    gap a forward seek skips, and the bytes a decoder produces to get past members
    nobody reads (a compressed TAR's listing, a solid RAR's prefix, a CAB folder, a 7z
    header stored compressed). A byte decoded again counts again. The read that crosses
    it raises :exc:`~archivey.exceptions.ResourceLimitError`, which stops an
    extraction. In an archive opened alone, that read decodes one byte past the cap.
    In a nested archive it can go further, because to fill an inner reader's read the
    outer reader decodes bytes that count too: by at most 64 KiB on one thread, at any
    depth. A step that cannot stop part way (a forward seek, the start of a solid RAR, a
    7z header stored compressed) is refused when it does not fit, but the outer reader's
    bytes for it can bring the total to at most about twice the cap. (In a member whose
    size is not known yet, a seek reads the gap in 64 KiB steps instead, so one that
    does not fit uses up the cap, as a read does.) A child whose cap
    is stricter than its outer readers' stops its own reads at its cap, but the bytes
    the outer readers decode for it are held only by their cap.

    The count never refills while the nest lives, so on a reader kept open for long
    (an :class:`~archivey.fsspec.ArchiveyFileSystem`, a reader a server shares) this
    bounds every read it ever serves. With no cap, a nest is still held to
    :attr:`max_ratio` times its outermost archive's size, counting each reader's
    bytes once per pass. Each reader's value is combined with the outermost reader's
    by taking the stricter one: a child can tighten the nest's cap, never loosen it.
    A reader whose combined value is ``None`` counts nothing, so its reads cost no
    counting: a child that sets a cap the outermost reader does not set counts the
    bytes of the readers that set one.
    """

    UNLIMITED: ClassVar[DecoderLimits]

    def __post_init__(self) -> None:
        check_limit_fields(self, cls="DecoderLimits")


DecoderLimits.UNLIMITED = DecoderLimits(
    max_decoder_memory=None,
    max_key_derivation_rounds=None,
    max_ppmd_held_input=None,
    max_ratio=None,
)


@dataclass(frozen=True)
class SpoolLimits:
    """Caps on what a reader writes to temporary storage, mostly copies of its source.

    Some reads need the archive as a file on disk even when the caller passed a stream.
    Today that is RAR: ``unrar`` and ``unar``, the programs that decode member data, take
    a filesystem path. For ``unrar``, a member of a RAR opened from a ``BytesIO`` or
    another file object has its packed bytes copied to a temporary file when it is read,
    or, in a solid archive, the packed bytes of its solid stream up to it. ``unar`` gets
    a copy of the whole archive (a volume set, in a temporary directory). A pass
    (``stream_members()``, ``extract_all()``) copies several members or solid streams at
    a time, and the whole archive only in the cases ``CostReceipt.notes`` names. Each
    copy is removed when the reader closes, or sooner.

    A source opened from a path is read in place and not copied, with two exceptions
    that are bounded here too. A RAR with a prefix before it (an SFX stub, say) read
    with ``rar_decompressor='unar'`` is copied from where the RAR starts. And files
    that must be linked into a temporary directory, which ``unar`` always reads from
    and ``unrar`` needs for an explicit list of volumes it would not find by name, are
    copied there when the system can make neither a symlink nor a hard link.

    Applied from the reader's open :attr:`ArchiveyConfig.spool_limits` for its lifetime.
    ``None`` on a field disables that guard. :attr:`UNLIMITED` disables it.
    """

    max_bytes: int | None = 2**30
    """Most bytes one reader may write to temporary storage. 1 GiB.

    That is what it copies from its source, and the sources a solid RAR pass keeps for
    file copies. With ``unrar`` 7.00 or later, a copy from a stream source that does not
    fit is written as RAR volumes instead, one on disk and charged at a time, so the
    member still reads. Any other copy that does not fit raises
    :class:`~archivey.exceptions.ResourceLimitError`, which names this field: before
    anything is written when the size is known, and otherwise before the copy passes the
    limit. What was written is then removed.

    The copy of a member, a solid stream or a batch counts while it is on disk, and one
    that is refused leaves later copies that fit to go ahead. A copy of the whole
    archive counts until the reader closes, and a volume set is one such copy. Once a
    whole copy is refused, later reads that need a copy are refused without copying
    again.

    ``0`` refuses every copy: a stream source then reads only the members archivey can
    read without ``unrar``, such as stored, unencrypted RAR members. The copy goes
    to the platform temporary directory (``tempfile.gettempdir()``); where that is
    memory-backed, such as ``tmpfs``, this limit is a memory limit.

    The same allowance holds the sources of RAR5 file copies (``rar -oi``) in a solid
    pass (``stream_members``, extraction): the pass keeps each source as it decodes
    it, up to 8 MiB in memory and the rest in a temporary file within this limit, so
    a copy does not decode the solid stream again. That file counts only from the
    source's first decoded byte, after any copy of the archive the pass needs, until
    the pass is past the last copy of every source in the file, or ends, and deletes
    it. A source the limit has no room for is not kept, and its copies decode it again
    from the archive; that is never refused.
    """

    max_seek_bytes: int | None = 2**30
    """Most decoded bytes the member streams of one nest may keep for seeking. 1 GiB.

    A member stream opened with ``open_archive(seekable_members=True)`` serves a
    backward seek by decoding again from a resume point, often the start of the
    member. Once a stream makes a backward seek that would decode bytes it has
    decoded before, it keeps what it decodes from then on: the first 8 MiB in memory,
    the rest in a temporary file. A later seek into kept bytes reads them and decodes
    nothing. A member stored as-is (no compression, no encryption) is a slice of the
    archive and keeps nothing; a stream read forward only keeps nothing. Neither does
    a member of a compressed TAR, whose seeks decode the archive stream itself again.
    A temporary file that cannot be written stops the keeping too, without an error.

    The allowance covers a whole nest: the readers opened with
    ``open_archive(parent=)`` draw from the outermost reader's, and a child's config
    can lower it, not raise it. Kept bytes are given back when their stream closes,
    and the temporary file is removed then. With no room left a stream stops keeping
    and its seeks decode again, as with ``0``; that never raises. Separate from
    :attr:`max_bytes`, so ``max_seek_bytes=0`` still allows a RAR source copy.

    ``0`` keeps nothing: every backward seek decodes again from the nearest resume
    point. The file goes to the platform temporary directory, as the copies above do.
    """

    UNLIMITED: ClassVar[SpoolLimits]

    def __post_init__(self) -> None:
        check_limit_fields(self, cls="SpoolLimits")


SpoolLimits.UNLIMITED = SpoolLimits(max_bytes=None, max_seek_bytes=None)


@dataclass(frozen=True)
class SalvageLimits:
    """Caps on the search a reader in salvage mode makes past damage.
    ``ArchiveyConfig(salvage=SalvageLimits())`` turns salvage mode on.

    Where damage stops the member walk, a salvage reader searches forward for the next
    header that passes its format's checks. These limits bound that search. Each walk of
    the archive counts from zero, and an archive read inside another
    (``ReaderContext.open_nested``) is a reader of its own. The limits that apply to
    every read apply to a salvage reader unchanged: a found member is decoded and
    extracted under :class:`DecoderLimits` and :class:`ExtractionLimits` like any other.

    A TAR salvage walk counts its own bookkeeping against
    ``ListingLimits.max_metadata_bytes``: the members it finds after damage and holds
    until it has searched the damaged ranges, and the offsets of the headers its
    search finds. Under a very small ``max_metadata_bytes`` (about 1 KiB), the listing
    can end in the limit's error before the members it lists fill the cap.
    """

    max_search_bytes: int | None = None
    """Most bytes one walk's searches may examine, all layers together (the
    archive's own bytes and a decoded stream inside it). ``None``, the default, does
    not cap the search: it searches each byte at most once per layer in a walk. A
    TAR walk's second pass also checks, and counts here, the bytes of a found
    member's data it passes to reach the block after it, once each. After damage in a
    compressed stream, a walk may look ahead to check where the archive's sizes put
    the next header: what it decodes for that counts too, and a look that would take
    more than is left is not made. When the header is not there, or another comes
    before it, the search then examines those bytes again and counts them again, so a
    look that fails can use up to half of what is left.

    When the cap is reached, the search stops there, records one
    ``ARCHIVE_REGION_SKIPPED`` with ``reason="search_limit"`` and lists nothing after
    it; the listing ends in the damage error, as it does without salvage. A search
    for the next segment of a damaged compressed stream also stops so, with or
    without this cap, when the trial decodes of its candidates that failed do more
    than four times the bytes it searched plus 1 MiB of work; the record's message
    names that bound.

    Only the listing walk records. A reader that walks the archive again from its
    start to reach a member's data searches the same way, up to the same cap counted
    from zero, so it finds the same members and records nothing; each such walk can
    cost the listing's search again.
    """

    max_reported_regions: int = 1_000
    """Most ``ARCHIVE_REGION_SKIPPED`` records one reader makes for ranges it skipped.

    This caps the records, not the search: past it, the search goes on, and one last
    record with ``reason="report_limit"`` counts the ranges not reported.
    """

    def __post_init__(self) -> None:
        check_limit_fields(self, cls="SalvageLimits")


@dataclass(frozen=True)
class RarOptions:
    """RAR settings, passed in :attr:`ArchiveyConfig.format_options`."""

    decompressor: RarDecompressor = RarDecompressor.AUTO
    """Which external program decompresses RAR member data. See :class:`RarDecompressor`.

    Accepts the member or its name (``"unrar"``, ``"unar"``, ``"auto"``, ``"none"``). The
    listing does not depend on it, except that the selected program decodes compressed
    RAR 1.5-4 comments.
    """

    unrar_path: str | os.PathLike[str] | None = None
    """The RARLAB ``unrar`` or ``rar`` program to run, as an absolute path, or ``None``
    to look for ``unrar`` and then ``rar`` on ``PATH``.

    When set, archivey runs that file and no other RARLAB program: ``PATH`` is not
    searched, so a program put there later cannot be picked up. It is still identified
    before it first runs, and one that is not RARLAB's, or older than 6.0, is refused as
    a missing one is. A relative path is refused, since it would depend on the current
    directory. Stored as a ``str``. :func:`~archivey.format_availability` answers for it
    when passed the config."""

    unar_path: str | os.PathLike[str] | None = None
    """The ``unar`` program to run, as an absolute path, or ``None`` to look for
    ``unar`` on ``PATH``. The same rules as :attr:`unrar_path`: when set, it is the only
    ``unar`` archivey runs, and it must pass the same identification and RAR5 check."""

    if TYPE_CHECKING:
        # The constructor takes a decompressor's string spelling too; see
        # ``ArchiveyConfig.__init__`` below for why this exists only for type checkers.
        def __init__(
            self,
            decompressor: RarDecompressor | RarDecompressorStr = ...,
            unrar_path: str | os.PathLike[str] | None = ...,
            unar_path: str | os.PathLike[str] | None = ...,
        ) -> None: ...

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "decompressor",
            coerce_enum(
                self.decompressor,
                RarDecompressor,
                call="RarOptions()",
                param="decompressor=",
            ),
        )
        for field_name in ("unrar_path", "unar_path"):
            object.__setattr__(
                self,
                field_name,
                _coerce_program_path(
                    f"RarOptions({field_name}=)", getattr(self, field_name)
                ),
            )


# The deprecated ``ArchiveyConfig`` fields, each with the options class and field that
# replace it.
_MOVED_TO_OPTIONS: dict[str, tuple[type, str]] = {
    "rar_decompressor": (RarOptions, "decompressor"),
    "unrar_path": (RarOptions, "unrar_path"),
    "unar_path": (RarOptions, "unar_path"),
}

# Archivey's own options classes: the only ``archivey`` classes ``format_options`` takes,
# and none of them may be subclassed there, since a reader looks its class up exactly.
_OPTIONS_CLASSES: tuple[type, ...] = (RarOptions,)


@dataclass(frozen=True)
class ArchiveyConfig:
    """Library tuning knobs passed as ``config=`` to :func:`open_archive`,
    :func:`open_stream` and :func:`detect_format`.

    Per-call operationals (``format``, ``streaming``, ``password``, extraction's
    ``members``/``filter``/``policy``/…) stay keyword arguments — not fields here.

    ``ArchiveyConfig.UNTRUSTED`` is for files you did not make, such as uploads. It
    opens only ``FormatPolicy.COMMON``, raises on damage (``DiagnosticPolicy.STRICT``),
    runs every native decoder in a child process (``NATIVE_DECODERS``), and lowers the
    limits: 10,000 members and 4 MiB of metadata per listing, 256 MiB of decoder memory
    (enough for every 7-Zip preset), 2**24 key-derivation rounds, and 500 MiB and
    10,000 entries per extraction. It turns rapidgzip off, so the result does not
    depend on the machine. Every other field keeps its default. Adjust it with
    ``dataclasses.replace(ArchiveyConfig.UNTRUSTED, ...)``.

    It guards against the archive's contents, not against the machine it runs on. It
    keeps ``RarOptions()``, so RAR data may go to ``unar``, which receives a password
    on its command line, where other users of the machine can see it. On a shared
    machine, add ``RarOptions(decompressor=RarDecompressor.UNRAR)`` to its
    ``format_options``.
    """

    UNTRUSTED: ClassVar[ArchiveyConfig]

    use_rapidgzip: AcceleratorMode = AcceleratorMode.AUTO
    """Whether to use the ``rapidgzip`` accelerator for gzip, zlib, raw deflate and
    bzip2.

    It decodes those codecs in parallel, and seeks faster from its own index. Under
    ``AUTO`` it is used for bzip2 only when the compressed input is known to be at
    least ``INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE`` bytes (or its size is unknown). For
    the others it is used only when the compressed input is known to be at least
    ``RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE`` bytes (or its size is unknown) and the
    decompressed size can be verified, so a truncated stream cannot be swallowed
    silently. With seeking asked for, that is enough. Without it, ``AUTO`` uses it only
    on Linux and macOS, when the size is known, the source can seek and the data
    compresses 3:1 or less: more compressible data, and Windows, where the child starts
    more slowly, read faster with the standard library.

    rapidgzip runs in a child Python process, because it aborts the process on a stream
    that ends early; starting one costs about 45 ms, which is why the ``AUTO`` threshold
    is 16 MiB. Each open stream has a child of its own. On Linux, the members of one
    archive file on disk reuse children: a member whose stream closed without an error
    hands its child to the next one, which skips the start. A reused child counts what
    earlier members left in its memory against ``max_decoder_memory``, so one that kept
    more than a quarter of the cap is not reused. Those children end when the archive
    closes. Where no child can be started (a frozen application, archivey imported from
    a zip, or a spawn or temporary file the operating system refuses), ``AUTO`` uses the
    standard library, logging one warning per process on the ``archivey.streams``
    logger, and ``ON`` raises :class:`~archivey.exceptions.ResourceUnavailableError`.
    ``OFF`` never starts a child.
    """

    use_indexed_bzip2: AcceleratorMode | None = None
    """Deprecated since 0.6.0: :attr:`use_rapidgzip` decides bzip2 too. Setting it warns,
    and archivey 0.7.0 removes it.

    While it is set, it decides bzip2 alone, as in 0.5. ``None``, the default, means
    bzip2 follows :attr:`use_rapidgzip`.
    """

    process_isolation: ProcessIsolation = ProcessIsolation.KNOWN_CRASHES
    """Which native decoders run in a child process. See :class:`ProcessIsolation`.

    Accepts the member or its name (``"known_crashes"``, ``"native_decoders"``,
    ``"none"``).
    """

    zip_unflagged_fallback_encoding: str | None = None
    """Deprecated since 0.6.0: pass :attr:`fallback_encoding`, which applies to every
    format. Setting it warns and moves the value into :attr:`fallback_encoding`, so the
    field always reads back as ``None``; archivey 0.7.0 removes it."""

    rar_decompressor: RarDecompressor | None = None
    """Deprecated since 0.6.0: pass ``format_options=[RarOptions(decompressor=...)]``.
    Setting it warns and moves the value into :attr:`format_options`, so the field
    always reads back as ``None``; archivey 0.7.0 removes it."""

    read_link_targets: bool = True
    """Whether the reader reads a symlink's target when the format stores it as member
    data (ZIP, 7z, RAR3/4) rather than in the header.

    ``True``: listing and a finished ``stream_members()`` pass read every such target,
    selected or not, so the report matches random access. On ZIP and 7z that can
    decompress data nobody selected and consult the password provider. ``False``: the
    reader reads none of them on its own; ``extract_all`` reads the targets of links its
    selector and filter accept, and ``open()`` reads the target of a link it follows.
    Fixed for the reader's lifetime.
    """

    extraction_limits: ExtractionLimits = ExtractionLimits()
    """Decompression-bomb guards for extraction. See :class:`ExtractionLimits`."""

    listing_limits: ListingLimits = ListingLimits()
    """Caps on the size of a member listing. See :class:`ListingLimits`."""

    decoder_limits: DecoderLimits = DecoderLimits()
    """Caps on what the archive may make a decoder allocate or compute.

    See :class:`DecoderLimits`.
    """

    spool_limits: SpoolLimits = SpoolLimits()
    """Caps on what a reader writes to temporary storage. See :class:`SpoolLimits`."""

    detection_budget: DetectionBudget = BALANCED_BUDGET
    """Upper bounds on what format detection may read and decode.

    Used by :func:`~archivey.open_archive` and :func:`~archivey.detect_format` alike.
    The default, ``BALANCED``, covers every format archivey reads at the offset it
    specifies, a self-extracting archive within 2 MiB of the start, and the content
    probes. ``FAST_BUDGET`` and ``THOROUGH_BUDGET`` in ``archivey.detection_cost``
    are the other presets; to change a single limit, ``dataclasses.replace`` one.
    """

    always_probe_content: bool = False
    """Whether detection tries every content probe, whatever the source is named.

    LZMA Alone, zlib and Brotli have no magic that detection can trust, so only a
    content probe (a trial decode of the first bytes) recognises them. Arbitrary binary
    files sometimes pass a probe, so by default :func:`~archivey.open_archive` and
    :func:`~archivey.detect_format` run a probe only when the source's name ends in one
    of that format's extensions: ``.lzma`` or ``.tlz`` for LZMA Alone, ``.zz`` or
    ``.zlib`` for zlib, ``.br`` or ``.brotli`` for Brotli, and the ``.tar.`` form of
    each except ``.tlz``. An extensionless raw stream of these formats is then refused
    with :class:`~archivey.FormatDetectionError`. If you read such sources, set this to
    ``True``, pass ``format=``, or use :func:`~archivey.open_stream`, which always tries
    every probe because its caller already says the source is a compressed stream.
    """

    discover_volumes: bool = True
    """Whether a path is read with the volumes found beside it.

    By default :func:`~archivey.open_archive` and :func:`~archivey.detect_format` read
    a path that names one part of a multi-volume set (``x.part1.rar``, ``x.7z.001``,
    ``x.r00``, or a self-extracting stub beside ``x.exe.001``) together with the other
    parts in the same directory, whichever part it names. A part found that way that is
    a symbolic link is refused with :class:`~archivey.exceptions.OpenError`, as it is found;
    swapping a part for a link after that is not caught. Set this to ``False`` to read
    a path as the one file it names: no other file is opened, and a numbered part is not
    reported as a set with parts missing. ``x.7z.001`` is read alone, so the 7z reader
    refuses what it finds; ``x.zip.001`` is refused by its name as a ZIP split segment.
    To read a set then, pass its volumes as a list. That suits a directory other users
    can write to, where a planted part (a hard link to a file the caller can read and
    they cannot, which looks like any file) would end up inside an extracted member.

    An ``fsspec.core.OpenFile`` is never searched, whatever this says: pass a remote
    set as a list of ``OpenFile`` objects. With this ``True`` a lone remote
    ``x.7z.001`` is still refused by its name, and the message says to pass the list.
    """

    diagnostic_policy: DiagnosticPolicy = field(default_factory=DiagnosticPolicy)
    """Whether each diagnostic code is ignored, collected or raised.

    See :class:`~archivey.DiagnosticPolicy`.
    """

    max_retained_diagnostic_references: int = 256
    """How many references to diagnostics the library keeps per collector.

    Each diagnostic retained in the summary takes a slot, and each one attached to a
    member takes another. Counts stay exact past the cap. A random-access member walk
    also keeps, until it ends, a record that a walk started over after a failure
    replays: the codes of the diagnostics emitted for the members it has built, and the
    full diagnostics only for the member being typed. That record takes no slot.
    """

    on_diagnostic: OnDiagnostic | None = None
    """Deprecated since 0.6.0: pass ``on_diagnostic=`` to :func:`~archivey.open_archive`,
    :func:`~archivey.open_stream`, :func:`~archivey.detect_format` or
    :class:`~archivey.fsspec.ArchiveyFileSystem`. Setting it warns; the call's keyword
    wins over it. archivey 0.7.0 removes it."""

    formats: FormatPolicy = field(default_factory=FormatPolicy)
    """Which formats this call may open. See :class:`~archivey.FormatPolicy`.

    The default allows every format archivey reads and every registered plugin format.
    """

    max_read_through: int = 2**20
    """The longest forward gap, in bytes, that reading a remote archive reads through
    rather than starting a new request.

    Applies only to an ``fsspec.core.OpenFile`` source, which archivey reads by range
    requests. When a read lands at most this many bytes past the end of the last fetch,
    archivey fetches the gap too and keeps the run of reads sequential: a TAR listing
    then hops over small members' data in a few large requests instead of one request
    per header. A longer gap starts a new request. The default, 1 MiB, sits just under
    the break-even of one request against its bytes on a typical object store (about
    30 ms at 50 MB/s). ``0`` fetches only the bytes a read needs.
    """

    unrar_path: str | os.PathLike[str] | None = None
    """Deprecated since 0.6.0: pass ``format_options=[RarOptions(unrar_path=...)]``.
    Setting it warns and moves the value into :attr:`format_options`, so the field
    always reads back as ``None``; archivey 0.7.0 removes it."""

    unar_path: str | os.PathLike[str] | None = None
    """Deprecated since 0.6.0: pass ``format_options=[RarOptions(unar_path=...)]``.
    Setting it warns and moves the value into :attr:`format_options`, so the field
    always reads back as ``None``; archivey 0.7.0 removes it."""

    recover_partial_data: PartialDataRecovery = PartialDataRecovery.BEFORE_DAMAGE
    """Which bytes a read that meets damage hands back before it raises: a
    :class:`PartialDataRecovery`, or its name as a string (``"off"``,
    ``"before_damage"``, ``"all"``). A ``bool`` is refused.

    ``BEFORE_DAMAGE``, the default, returns the bytes before damaged compressed data,
    at the cost of a second decode of the damaged part. ``OFF`` skips that work. ``ALL``
    also returns the bytes of a read that fails a checksum or size check, and raises the
    check's error on the next read. (Brotli still decodes again under ``OFF`` to tell
    bytes after its stream from damage: that decides which error is raised, not which
    bytes come back.)

    A compressed TAR's own stream recovers its bytes before damage at every level, so
    every member that ends before the damage is still read whole; the member the damage
    cuts may still hand back its first bytes. The same archive gives the same members
    and the same error at every level: only the partial bytes before an error differ.
    """

    salvage: SalvageLimits | None = None
    """Salvage mode: ``None``, the default, leaves it off. A :class:`SalvageLimits`
    turns it on, under those caps: where damage ends the default listing, the reader
    searches forward for the next header that passes the format's checks and adds the
    members found there, flagged ``MEMBER_FOUND_BY_SCAN``. In an undamaged ZIP it adds
    the members the archive's index leaves out, flagged ``MEMBER_HIDDEN``. Every member
    the default lists stays. Content found with no usable header, such as a 7z packed
    stream, is listed under ``__salvaged__/`` and flagged ``MEMBER_NAME_UNKNOWN``; so is
    each part of a damaged ``.gz``, ``.lz``, ``.zst``, ``.lz4``, ``.bz2`` or ``.xz``
    file that decodes after the damage, as ``data.txt.segment-0002``. The listing still
    ends in the default's error. Nothing proves a found member belongs to the archive,
    so never use salvage to decide what an archive holds or whether it is safe.

    Salvage needs a seekable source: :func:`~archivey.open_archive` refuses it with
    ``streaming=True`` or ``pipe=True``, also when it comes from the config a
    ``parent=`` reader passes on; open that child with
    ``dataclasses.replace(config, salvage=None)`` to keep the other settings. A format
    with no salvage search reads as usual and records ``SALVAGE_UNAVAILABLE``. Only
    :func:`~archivey.open_archive`, and what opens through it such as
    ``ArchiveyFileSystem``, reads this field: :func:`~archivey.open_stream` ignores it
    and records nothing.
    """

    format_options: Sequence[object] = ()
    """The settings of single formats: one options object per format, such as
    :class:`RarOptions`, at most one of each class. A format
    with no object here uses its class's defaults. Stored as a ``tuple``.

    A plugin's format can have an options class of its own, passed here the same way.
    """

    fallback_encoding: str | None = None
    """Encoding for a member name that declares none and whose bytes are not valid
    UTF-8, in every format whose names can lack a declared encoding: ZIP, TAR, ISO,
    RAR 1.5-4, CPIO, ar, RPM, makeself, SquashFS, CAB, XAR, LHA and ARJ.

    A name whose bytes are valid UTF-8 is decoded as UTF-8 whatever this says, and a
    name whose archive declares its encoding (a ZIP name with the UTF-8 flag, a RAR5
    name) is decoded as declared. ``None`` keeps each format's own fallback: cp437 for
    ZIP, as the ZIP specification says, the host's code page for RAR 1.5-4, and
    surrogate escapes for the others, which keep every stored byte as a lone surrogate.
    Set a code page (``"cp1252"``, ``"cp866"``, ``"shift_jis"``) for archives known to
    come from one, or ``"auto"`` for archives of unknown origin (below). A byte the
    codec does not define survives as a lone surrogate, and
    ``member.raw_name`` keeps the stored bytes. Each name decoded by a fallback is
    reported as ``MEMBER_NAME_FALLBACK_ENCODING``, naming the codec it used, since a
    different setting could change it. A RAR5 name that is not UTF-8 gets no such
    report: it keeps its bytes as surrogate escapes, and one in a form no RAR writer
    makes is reported as ``MEMBER_NAME_ENCODING_MISMATCH`` instead. 7z, directory and
    single-file sources decode names another way and do not read it.

    ``"auto"`` guesses the code page of each archive from the names in it that are not
    valid UTF-8. ``member.name_encoding`` says what it guessed. It works best on scripts
    other than Latin: a few Japanese, Chinese, Korean or Russian names usually settle
    it, while ``café.txt`` alone reads the same in too many code pages. A name is
    guessed from the names listed up to it, so a pipe and a file give the same names,
    unless a ZIP's two headers for a member disagree on its name or UTF-8 flag. Until
    those names settle the code page, a name keeps the format's own fallback; the first
    folder's name often does. A guess can be wrong. Comments and user names are never
    guessed.
    """

    decode_threads: int | Literal["auto"] = 1
    """How many threads decode a pass's data ahead of it. ``1``, the default, decodes
    on the calling thread alone. ``"auto"`` is one for each CPU the process may run on;
    a container's CPU quota is not seen, so give a number there.

    With more, ``stream_members()``, ``extract_all()`` and ``verify_all()`` decode the
    next independent parts of the archive while your code handles this one: large
    deflated ZIP members, and the solid blocks of a 7z archive, with one large block
    split at its restart points. The order, the bytes and the errors are the same, and
    every callback still runs on the thread that reads the pass. ``open()`` and
    ``read()`` do not use it.

    It holds up to about 128 MiB of decoded data, and one more decoder for each thread;
    the threads' LZMA dictionaries together stay within
    :attr:`DecoderLimits.max_decoder_memory`, with fewer threads if need be. Members
    left out with ``members=`` are not decoded ahead: a predicate is then asked about
    every member at the start of ``stream_members()``. A member skipped in the caller's
    loop may have been decoded already. It is ignored for other data,
    for archives read from a remote file or from inside another archive, and with
    ``process_isolation=ProcessIsolation.NATIVE_DECODERS``.
    """

    if TYPE_CHECKING:
        # The constructor's input types, wider than the fields for the enum fields and
        # ``detection_budget``: ``__post_init__`` converts a string spelling (or a
        # preset) to what the field holds, so a typed caller writing
        # ``process_isolation="none"``, as documented, needs no suppression, and a
        # caller reading the field sees the member only. ``@dataclass`` does not
        # replace an ``__init__`` the class body defines, and this one exists only for
        # type checkers, so the runtime keeps the generated one. Each default is
        # ``...`` here: the field's own default applies, and is not written twice.
        # ``tests/test_api_surface.py`` fails if this and the generated ``__init__``
        # differ in anything but the widened annotations.
        def __init__(
            self,
            use_rapidgzip: AcceleratorMode | AcceleratorModeStr = ...,
            use_indexed_bzip2: AcceleratorMode | None | AcceleratorModeStr = ...,
            process_isolation: ProcessIsolation | ProcessIsolationStr = ...,
            zip_unflagged_fallback_encoding: str | None = ...,
            rar_decompressor: RarDecompressor | None | RarDecompressorStr = ...,
            read_link_targets: bool = ...,
            extraction_limits: ExtractionLimits = ...,
            listing_limits: ListingLimits = ...,
            decoder_limits: DecoderLimits = ...,
            spool_limits: SpoolLimits = ...,
            detection_budget: (
                DetectionBudget | DetectionBudgetPreset | DetectionBudgetPresetStr
            ) = ...,
            always_probe_content: bool = ...,
            discover_volumes: bool = ...,
            diagnostic_policy: DiagnosticPolicy = ...,
            max_retained_diagnostic_references: int = ...,
            on_diagnostic: OnDiagnostic | None = ...,
            formats: FormatPolicy = ...,
            max_read_through: int = ...,
            unrar_path: str | os.PathLike[str] | None = ...,
            unar_path: str | os.PathLike[str] | None = ...,
            recover_partial_data: PartialDataRecovery | PartialDataRecoveryStr = ...,
            salvage: SalvageLimits | None = ...,
            format_options: Sequence[object] = ...,
            fallback_encoding: str | None = ...,
            decode_threads: int | Literal["auto"] = ...,
        ) -> None: ...

    def __post_init__(self) -> None:
        """Check the fields at construction, and convert the ones that hold enums or
        program paths.

        A config field is read wherever it is needed, which is never where it was
        written: ``ArchiveyConfig(extraction_limits="none")`` builds fine and then
        fails part-way through an extraction as ``AttributeError: 'str' object has no
        attribute 'max_extracted_bytes'`` — a private attribute name, and no mention of
        the argument the caller actually got wrong. Checking ``config=`` at the entry
        points does not reach this: the object passed there *is* an ``ArchiveyConfig``,
        and the wrong type is one field in.

        The steps run in this order, not field order: with several bad fields, the
        first check that fails is the error the caller sees.
        """
        _check_policy_fields(self)
        _convert_detection_budget(self)
        _check_guard_switches(self)
        # Archivey's own copies of a caller's config (``copy_config_quietly``) pass
        # the field on as if it were set again; only the caller's construction warns.
        # The warning stays in this method so that ``stacklevel=3`` names the caller's
        # line: one level is this method, the next is the dataclass ``__init__``.
        if self.use_indexed_bzip2 is not None and not copying_config():
            warnings.warn(
                "ArchiveyConfig.use_indexed_bzip2 is deprecated: use_rapidgzip decides "
                "bzip2 too. archivey 0.7.0 removes it.",
                DeprecationWarning,
                stacklevel=3,
            )
        # A callback a call passed as a keyword travels in archivey's copies of the
        # config wrapped, so a later copy of those does not warn either.
        if (
            self.on_diagnostic is not None
            and not isinstance(self.on_diagnostic, CallbackFromCall)
            and not copying_config()
        ):
            warnings.warn(
                "ArchiveyConfig(on_diagnostic=) is deprecated: pass the callback to "
                "open_archive(), open_stream() or detect_format(), which a nested "
                "open_archive(parent=) inherits. archivey 0.7.0 removes the field.",
                DeprecationWarning,
                stacklevel=3,
            )
        _fold_zip_fallback_encoding(self)
        moved = [name for name in _MOVED_TO_OPTIONS if getattr(self, name) is not None]
        if moved and not copying_config():
            spelled = ", ".join(
                f"{name}= -> {_MOVED_TO_OPTIONS[name][0].__name__}"
                f"({_MOVED_TO_OPTIONS[name][1]}=)"
                for name in moved
            )
            warnings.warn(
                f"ArchiveyConfig({spelled}) is deprecated: pass the options object in "
                "format_options=[...]. archivey 0.7.0 removes the old fields.",
                DeprecationWarning,
                stacklevel=3,
            )
        _convert_format_options(self, moved)
        _check_scalar_fields(self)
        _convert_enum_fields(self)
        _refuse_unusable_forced_accelerator(self)


# The helpers below are the steps of ``ArchiveyConfig.__post_init__``. The ones that
# convert a field write it with ``object.__setattr__``, because the dataclass is
# frozen; the checks reject without writing, so they need no such thing.


def _check_policy_fields(config: ArchiveyConfig) -> None:
    """Refuse a limits or policy field that does not hold an object of its own class."""
    instance_fields: tuple[tuple[str, type], ...] = (
        ("extraction_limits", ExtractionLimits),
        ("listing_limits", ListingLimits),
        ("decoder_limits", DecoderLimits),
        ("spool_limits", SpoolLimits),
        ("diagnostic_policy", DiagnosticPolicy),
        ("formats", FormatPolicy),
    )
    for field_name, expected in instance_fields:
        check_instance(
            getattr(config, field_name),
            expected,
            call=f"ArchiveyConfig({field_name}=…)",
            allow_none=False,
        )
    check_instance(
        config.salvage,
        SalvageLimits,
        call="ArchiveyConfig(salvage=…)",
        allow_none=True,
    )


def _convert_detection_budget(config: ArchiveyConfig) -> None:
    """Replace a :class:`DetectionBudgetPreset` member, or its name, with its budget.

    The field then always holds the :class:`DetectionBudget` that detection reads, so
    its annotation is the budget alone; the constructor's input type also names the
    preset and ``DetectionBudgetPresetStr``, for the reason :func:`_convert_enum_fields`
    gives.
    """
    if isinstance(config.detection_budget, DetectionBudget):
        return
    preset = coerce_enum(
        config.detection_budget,
        DetectionBudgetPreset,
        call="ArchiveyConfig()",
        param="detection_budget=",
        also_accepts="DetectionBudget",
    )
    object.__setattr__(config, "detection_budget", DetectionBudget.for_preset(preset))


def _check_guard_switches(config: ArchiveyConfig) -> None:
    """Refuse a boolean switch that does not hold a real ``bool``.

    A string such as ``"false"`` is truthy, so it would silently turn a refusal off.
    """
    for field_name in (
        "read_link_targets",
        "always_probe_content",
        "discover_volumes",
    ):
        check_instance(
            getattr(config, field_name),
            bool,
            call=f"ArchiveyConfig({field_name}=…)",
            allow_none=False,
        )


def _check_scalar_fields(config: ArchiveyConfig) -> None:
    """Check the callback, the ZIP fallback encoding and the integers."""
    check_callable(config.on_diagnostic, call="ArchiveyConfig(on_diagnostic=…)")
    check_limit(
        config.max_read_through,
        cls="ArchiveyConfig",
        field_name="max_read_through",
        allow_none=False,
    )
    check_limit(
        config.max_retained_diagnostic_references,
        cls="ArchiveyConfig",
        field_name="max_retained_diagnostic_references",
        allow_none=False,
    )
    threads = config.decode_threads
    if isinstance(threads, str):
        if threads != "auto":
            raise _UsageValueError(
                "ArchiveyConfig.decode_threads takes an int of at least 1 or 'auto', "
                f"but got {threads!r}."
            )
        return
    check_limit(
        threads, cls="ArchiveyConfig", field_name="decode_threads", allow_none=False
    )
    if threads < 1:
        raise _UsageValueError("ArchiveyConfig.decode_threads must be at least 1.")


def _convert_enum_fields(config: ArchiveyConfig) -> None:
    """Replace each enum field's value, a member or its name, with the member.

    The fields are **converted** rather than only checked because their consumers
    test them with ``is`` (:meth:`AcceleratorMode.enabled_for`, for one): a string
    that survived construction would not be refused on use, it would read as "neither
    ON nor OFF" and silently take the AUTO path. Converting here means the field
    always holds a member, and a bad spelling names itself at the call site that
    wrote it rather than during some later stream open.

    The fields are annotated with the enum alone, because that is what they hold once
    constructed, and every consumer of the attribute reads that annotation. The
    constructor's input types are wider: the ``__init__`` declared for type checkers in
    the class body takes the enum or its ``Literal`` alias (``AcceleratorModeStr``,
    ``ProcessIsolationStr``, ``RarDecompressorStr``). The docs show these fields set by
    their string spellings, and a typed caller who copies such an example must not need
    a suppression for it; a misspelling is still a type error, because the alias lists
    the spellings, not ``str``.
    """
    # Each call names its enum class directly: ``tests/test_enum_arguments.py`` reads
    # the coerced classes from the second argument of every ``coerce_enum`` call.
    for field_name in ("use_rapidgzip", "use_indexed_bzip2"):
        if getattr(config, field_name) is None and field_name == "use_indexed_bzip2":
            continue
        object.__setattr__(
            config,
            field_name,
            coerce_enum(
                getattr(config, field_name),
                AcceleratorMode,
                call="ArchiveyConfig()",
                param=f"{field_name}=",
            ),
        )
    object.__setattr__(
        config,
        "process_isolation",
        coerce_enum(
            config.process_isolation,
            ProcessIsolation,
            call="ArchiveyConfig()",
            param="process_isolation=",
        ),
    )
    recover = config.recover_partial_data
    if isinstance(recover, bool):
        # The field was a bool before it was this enum: name the level that does what
        # the bool did, rather than only listing the spellings.
        level = "BEFORE_DAMAGE" if recover else "OFF"
        raise _UsageTypeError(
            f"ArchiveyConfig() takes a PartialDataRecovery for recover_partial_data=, "
            f"not a bool: use PartialDataRecovery.{level} for {recover}."
        )
    object.__setattr__(
        config,
        "recover_partial_data",
        coerce_enum(
            config.recover_partial_data,
            PartialDataRecovery,
            call="ArchiveyConfig()",
            param="recover_partial_data=",
        ),
    )


def _refuse_unusable_forced_accelerator(config: ArchiveyConfig) -> None:
    """Refuse an accelerator set to ``ON`` that the rest of the config turns off.

    rapidgzip runs only in a child process, so ``process_isolation=NONE`` rules it
    out, and so does excluding the library in :attr:`ArchiveyConfig.formats`. ``ON``
    asks for the accelerator by name, so the conflict is refused when the config is
    built rather than when a stream opens.
    """
    forced = next(
        (
            field_name
            for field_name in ("use_rapidgzip", "use_indexed_bzip2")
            if getattr(config, field_name) is AcceleratorMode.ON
        ),
        None,
    )
    if forced is None:
        return
    if config.process_isolation is ProcessIsolation.NONE:
        raise _UsageValueError(
            f"ArchiveyConfig({forced}=ON) cannot be combined with "
            "process_isolation=NONE: rapidgzip runs only in a child "
            "process. Use AUTO or OFF, or another process_isolation."
        )
    if OptionalLibrary.RAPIDGZIP in config.formats._libraries_off:
        raise _UsageValueError(
            f"ArchiveyConfig({forced}=ON) cannot be combined with "
            "a formats=FormatPolicy that turns rapidgzip off "
            "(exclude_libraries= or only_libraries=), which turns that "
            "accelerator off. Use AUTO or OFF, or let rapidgzip run."
        )


def _convert_format_options(config: ArchiveyConfig, moved: list[str]) -> None:
    """Store ``format_options`` as a tuple of options objects, at most one per class,
    with the deprecated fields named in ``moved`` folded in as their options objects.

    The folded fields are cleared, so they always read back as ``None`` and a
    ``dataclasses.replace`` copy never passes them again: only the construction that
    names them decides with them. Beside them, an equal object is the same setting and
    a different one is refused."""
    value = config.format_options
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _UsageTypeError(
            "ArchiveyConfig(format_options=) takes a list or tuple of options objects, "
            f"got {type(value).__name__}."
        )
    by_class: dict[type, object] = {}
    for item in value:
        if (
            not dataclasses.is_dataclass(item)
            or isinstance(item, type)
            or not _frozen_dataclass(item)
            or (
                type(item).__module__.split(".")[0] == "archivey"
                and type(item) not in _OPTIONS_CLASSES
            )
            or (
                isinstance(item, _OPTIONS_CLASSES)
                and type(item) not in _OPTIONS_CLASSES
            )
        ):
            raise _UsageTypeError(
                "ArchiveyConfig(format_options=) takes options objects, instances of "
                "a frozen dataclass a format reads its settings from (RarOptions, or "
                f"a plugin's own), got {type(item).__name__}."
            )
        if type(item) in by_class:
            raise _UsageValueError(
                f"ArchiveyConfig(format_options=) got two {type(item).__name__} "
                "objects; pass one."
            )
        _check_plain_fields(item)
        by_class[type(item)] = item
    folded: dict[type, dict[str, object]] = {}
    for name in moved:
        cls, field_name = _MOVED_TO_OPTIONS[name]
        value = getattr(config, name)
        try:
            cls(**{field_name: value})
        except (_UsageTypeError, _UsageValueError) as exc:
            # Name the field the caller wrote, not only the options class it moved to.
            raise type(exc)(
                f"ArchiveyConfig({name}=) (now {cls.__name__}({field_name}=)): {exc}"
            ) from exc
        folded.setdefault(cls, {})[field_name] = value
    for cls, fields in folded.items():
        made = cls(**fields)
        given = by_class.get(cls)
        if given is None:
            by_class[cls] = made
        elif any(getattr(given, f) != getattr(made, f) for f in fields):
            # Only the fields the caller wrote: the object's others are its own.
            old = ", ".join(n for n in moved if _MOVED_TO_OPTIONS[n][0] is cls)
            raise _UsageValueError(
                f"ArchiveyConfig() got {old}= beside a {cls.__name__} in "
                f"format_options=; pass the {cls.__name__} alone."
            )
    for name in moved:
        object.__setattr__(config, name, None)
    object.__setattr__(config, "format_options", tuple(by_class.values()))


# What an options field may hold (archive-reading spec): text, a number, a boolean, a
# named choice or a path, or nothing. Each is immutable, so a config stays hashable
# and no caller can change one after it is built.
_PLAIN_VALUE_TYPES: tuple[type, ...] = (str, int, float, Enum, pathlib.PurePath)


def _check_plain_fields(item: object) -> None:
    """Raise ``ArchiveyUsageError`` unless each field of the options object ``item``
    holds a plain value."""
    # Only a frozen dataclass instance reaches here (``_convert_format_options``).
    for f in dataclasses.fields(cast("Any", item)):
        value = getattr(item, f.name)
        if value is not None and not isinstance(value, _PLAIN_VALUE_TYPES):
            raise _UsageTypeError(
                f"ArchiveyConfig(format_options=) got a {type(item).__name__} whose "
                f"{f.name} is a {type(value).__name__}; an options field holds text, "
                "a number, a boolean, a named choice or a path."
            )


def _fold_zip_fallback_encoding(config: ArchiveyConfig) -> None:
    """Check ``fallback_encoding``, and move a deprecated
    ``zip_unflagged_fallback_encoding`` into it, warning at the caller's line."""
    old = config.zip_unflagged_fallback_encoding
    if old is not None:
        if not copying_config():
            warnings.warn(
                "ArchiveyConfig(zip_unflagged_fallback_encoding=) is deprecated: pass "
                "fallback_encoding=, which applies to every format. archivey 0.7.0 "
                "removes it.",
                DeprecationWarning,
                stacklevel=4,
            )
        check_encoding(
            old,
            call="ArchiveyConfig(zip_unflagged_fallback_encoding=…)",
        )
        if config.fallback_encoding is not None and config.fallback_encoding != old:
            raise _UsageValueError(
                "ArchiveyConfig() got zip_unflagged_fallback_encoding= beside a "
                "different fallback_encoding=; pass fallback_encoding= alone."
            )
        object.__setattr__(config, "fallback_encoding", old)
        object.__setattr__(config, "zip_unflagged_fallback_encoding", None)
    check_encoding(config.fallback_encoding, call="ArchiveyConfig(fallback_encoding=…)")


def _frozen_dataclass(item: object) -> bool:
    """Whether ``item``'s class is a dataclass declared ``frozen=True``."""
    cls: Any = type(item)
    params = getattr(cls, "__dataclass_params__", None)
    return params is not None and bool(params.frozen)


def _coerce_program_path(call: str, value: object) -> str | None:
    """An ``unrar_path=`` / ``unar_path=`` value as an absolute ``str``, or ``None``;
    ``call`` names the argument in a refusal."""
    if value is None:
        return None
    if isinstance(value, bytes) or not isinstance(value, (str, os.PathLike)):
        raise _UsageTypeError(
            f"{call} takes a path as a str or os.PathLike, got {type(value).__name__}."
        )
    path = os.fspath(value)
    if not isinstance(path, str):
        raise _UsageTypeError(f"{call} takes a str path, got a bytes one.")
    # ``PurePath.is_absolute`` needs a drive or share on Windows on every version;
    # ``os.path.isabs`` before 3.13 accepts a root-relative ``/usr/bin/unrar``.
    if not path or not pathlib.PurePath(path).is_absolute():
        raise _UsageValueError(
            f"{call} takes an absolute path, got {quoted(path)}: a relative one would "
            "depend on the current directory."
        )
    if "\0" in path:
        raise _UsageValueError(f"{call} got a path with a NUL character.")
    return path


DEFAULT_ARCHIVEY_CONFIG = ArchiveyConfig()
"""The configuration used when a call is given no ``config=``: ``ArchiveyConfig()``."""

ArchiveyConfig.UNTRUSTED = ArchiveyConfig(
    formats=FormatPolicy.COMMON,
    diagnostic_policy=DiagnosticPolicy.STRICT,
    process_isolation=ProcessIsolation.NATIVE_DECODERS,
    listing_limits=ListingLimits(max_members=10_000, max_metadata_bytes=4 * 2**20),
    decoder_limits=DecoderLimits(
        max_decoder_memory=256 * 2**20, max_key_derivation_rounds=2**24
    ),
    extraction_limits=ExtractionLimits(
        max_extracted_bytes=500 * 2**20, max_entries=10_000
    ),
    use_rapidgzip=AcceleratorMode.OFF,
)


@dataclass(frozen=True)
class PasswordRequest:
    """Context passed to a :data:`PasswordProvider` when a password is needed."""

    member: ArchiveMember | None
    """The member being decrypted, or ``None`` for archive-level (header) decryption."""

    attempt: int
    """1 on the first ask for this unit; increments on every later ask for it.

    Each ask follows a failure: either the previous answer failed to decrypt the unit,
    or it was a password that had already failed for this unit (a known-good password
    from an earlier unit, a listed candidate) and was skipped without a second try.
    A repeated answer is never decrypted twice. Asking stops when the provider returns
    ``None``, or after three answers in a row that it had already given for this unit;
    one or two repeats in a row do not stop it, so a person at a prompt who types the
    same password again is asked again. A provider walking a stored list should skip
    duplicates in it: three equal entries in a row end the asking.
    """


PasswordProvider = Callable[[PasswordRequest], str | bytes | None]
"""Callable consulted when static password candidates fail for an encrypted unit."""

PasswordInput = str | bytes | Sequence[str | bytes] | PasswordProvider | None
"""Accepted ``password=`` shapes: one value, an ordered candidate list, a provider, or None."""


#: The public names of this module. The most used of them are also re-exported at
#: the package root (see archivey.__all__).
__all__ = [
    "DEFAULT_ARCHIVEY_CONFIG",
    "INDEXED_BZIP2_AUTO_MIN_COMPRESSED_SIZE",
    "RAPIDGZIP_AUTO_MIN_COMPRESSED_SIZE",
    "AcceleratorMode",
    "ArchiveyConfig",
    "DecoderLimits",
    "ExtractionLimits",
    "ListingLimits",
    "PartialDataRecovery",
    "PasswordInput",
    "PasswordProvider",
    "PasswordRequest",
    "ProcessIsolation",
    "RarDecompressor",
    "RarOptions",
    "SalvageLimits",
    "SpoolLimits",
]
