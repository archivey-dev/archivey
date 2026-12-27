"""Native RAR reader backend.

Module split:

- :mod:`.detect` — validates a RAR signature hit for format detection
- :mod:`.parser` — picks the header walk per volume, multi-volume merge; the walks
  are :mod:`.rar3` and :mod:`.rar5`, their shared records :mod:`.headers`
- :mod:`.crypto` — password normalisation, key derivation, header decryption
- :mod:`.unrar` — find and spawn RARLAB ``unrar p`` (password on stdin;
  ``-n./member``)
- :mod:`.unar` — the refusals and pipe layout when the caller selects ``unar``
  (``RarOptions.decompressor``); the process itself is
  :mod:`archivey.internal.external.unar`
- :mod:`.synthetic` — small RAR files holding only the headers and packed bytes
  one read needs, so ``unrar`` neither walks nor copies the whole archive
- :mod:`.passwords` — the password candidates and what trying them settled
- :mod:`.spool` — the volume set, the links and copies ``unrar`` and ``unar`` read,
  and the reader's spool budget
- :mod:`.synthetic_files` — the synthetic archives a reader keeps on disk, and
  their spool charges
- :mod:`.copy_sources` — keeps the bytes a solid pass decodes for the RAR5 file
  copies that read them later
- this module — ``BaseArchiveReader``: list from the parser; member **data** via unrar,
  or via ``unar`` when selected

Data-open shapes, under ``unrar``:

- Stored, unencrypted, every part found → direct sliced view (no ``unrar``),
  whatever the solid flag; a split member's part views are joined
- Stored, encrypted with AES (RAR 2.9 and later), in one part → the direct view
  decrypted here (no ``unrar``), when ``cryptography`` is installed
- ``RarDecompressor.NONE`` → only those direct views; every other read is refused
- Any other ``open()`` → one ``unrar p`` per read, on a synthetic archive of the
  member (non-solid) or of its solid stream up to it (solid). A large member of an
  archive on disk, and a header the synthetic archive cannot carry, are read from
  the original archive with an include mask instead (``RarReader._synthetic_file``)
- Solid pass (``stream_members`` / extraction) → one program's output, read
  through :class:`SolidBlockReader` and cut by offset
  (``RarReader._drive_solid_pass``). Over a stream source whose packed members
  pass one run, with an ``unrar`` that reads rolling volumes, one ``unrar`` run fed
  the members as volumes (:mod:`.rolling`); with an older one, when the pass
  splits into runs (``RarReader._solid_pass_run_plan``), one ``unrar`` run per run of
  whole solid streams (:class:`_SolidPassPipe`); otherwise one pipe over a copy of
  the whole archive
- A stream source's copy over 64 MiB packed, or one the spool limit has no room for,
  is fed to ``unrar`` as rolling volumes too, when it reads them (:class:`_RollingRead`)
- Stream / non-path sources may be copied to a temp file when a program needs the
  original archive, so it can open a real path (and resolve sibling volumes)

Under ``unar`` the direct views are the same, but no synthetic archive is built:
``open()`` runs ``unar -i <index>``, and a solid pass runs one ``unar`` over every entry,
or over the readable ones by index when some are refused (:mod:`.unar`). Both read
the whole archive, from a private directory that holds its volumes linked or copied
(``RarSpool.unar_path``).

WinRAR ``-ver`` history members are presented as ``path;n`` (see
:func:`_presented_filename`). Passwords feed three places: header parse, ``unrar``,
and RAR5 ConvertHashToMAC when checksums are tweaked.
"""

from __future__ import annotations

import bisect
import functools
import hashlib
import io
import itertools
import os
import re
import subprocess
import unicodedata
import zlib
from collections.abc import Callable, Generator, Hashable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from archivey.config import ArchiveyConfig, RarDecompressor, RarOptions, SpoolLimits
from archivey.cost import AccessCost, CostReceipt, ListingCost, StreamCapability
from archivey.diagnostics import (
    DiagnosticCode,
    DigestContext,
    MemberHeaderDamageContext,
)
from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    EncryptionError,
    LinkTargetNotFoundError,
    LinkTargetNotFoundReason,
    PackageNotInstalledError,
    ReadError,
    ResourceLimitError,
    ResourceUnavailableError,
    StreamNotSeekableError,
    TruncatedError,
    UnsupportedFeatureError,
    raw_message_of,
)
from archivey.internal.backends.rar.copy_sources import FileCopySources
from archivey.internal.backends.rar.crypto import (
    convert_blake2sp_to_mac,
    convert_crc_to_mac,
    rar5_data_key,
    rar5_hash_key,
)
from archivey.internal.backends.rar.detect import validate_rar_main_header
from archivey.internal.backends.rar.diagnostics import (
    emit_end_block_damaged,
    emit_end_block_missing,
    emit_header_record_diagnostics,
    emit_member_found,
    emit_rar_salvage_unavailable,
    emit_service_header_diagnostics,
    emit_trailing_data,
    emit_unknown_redirect,
    report_unchecked_after_damage,
)
from archivey.internal.backends.rar.headers import (
    _RAR3_M0,
    _RAR5_XREDIR_REPARSE_POINTS,
    NEED_FIRST_VOLUME_MSG,
    RAR5_ID,
    RAR_ID,
    RarArchive,
    RarEncryptionInfo,
    RarMemberInfo,
    RarOwner,
    _Rar3Comment,
    _rar5_redirect_target,
    comment_metadata_bytes,
    header_metadata_bytes,
    mark_missing_next_volume,
    walked_members,
)
from archivey.internal.backends.rar.parser import parse_rar_archive, parse_rar_volumes
from archivey.internal.backends.rar.passwords import (
    PasswordCheck,
    RarPasswords,
    _password_as_str,
    _undecodable_with_candidate,
)
from archivey.internal.backends.rar.rar3 import (
    RAR3_AES_EXTRACT_VERSION,
    decode_rar3_cmt_text,
)
from archivey.internal.backends.rar.rar5 import (
    _RAR5_XENC_AES256,
    RAR5_XENC_TWEAKED,
)
from archivey.internal.backends.rar.rolling import (
    RollingVolumes,
    VolumeFeeder,
    start_rolling_unrar,
)
from archivey.internal.backends.rar.spool import RarSpool
from archivey.internal.backends.rar.synthetic import (
    HeaderKeys,
    SyntheticArchive,
    SyntheticMember,
    SyntheticUnsupported,
    check_against_listing,
    has_packed_data,
    member_headers,
    member_size_bound,
    patch_header,
    placeholder_mask,
    placeholder_name,
    read_stored_header,
    solid_chain,
    solid_run_starts,
)
from archivey.internal.backends.rar.synthetic_files import (
    RarSyntheticFiles,
    _SolidRead,
    _SyntheticFile,
)
from archivey.internal.backends.rar.unar import (
    REFUSE_NON_ASCII_PASSWORD,
    UNAR_PURPOSE,
    UnarRarPolicy,
    restarts_decoder,
    solid_after_undecodable,
    solid_after_undecodable_reason,
    unar_dictionary_costs,
    uses_no_dictionary,
)
from archivey.internal.backends.rar.unrar import (
    UNAR_BY_POSITION_HINT,
    decompress_rar3_blob,
    find_rarlab_unrar,
    open_unrar_p,
    rarlab_unrar_missing,
    unrar_mask_carries_non_ascii,
    unrar_matches_names_as_windows,
    unrar_plain_name_max,
    unrar_reads_rolling_volumes,
)
from archivey.internal.base_reader import (
    MAX_LINK_TARGET_BYTES,
    BaseArchiveReader,
    ReadBackend,
    SolidRun,
    pass_has_data,
)
from archivey.internal.config import (
    KeyDerivationBudget,
    check_decoder_memory,
    format_options_of,
)
from archivey.internal.diagnostics_collector import DiagnosticCollector
from archivey.internal.excluded_libraries import as_reported
from archivey.internal.external.cli import ProcessOutputStream, signal_exit_error
from archivey.internal.external.unar import (
    UnarOutputStream,
    find_unar,
    open_unar_stdout,
    unar_password_supported,
)
from archivey.internal.file_copy_pass import DEFAULT_FILE_COPY_PASS, FileCopyPass
from archivey.internal.hashing import crc32_digest
from archivey.internal.hashing.blake2sp import Blake2sp
from archivey.internal.listing_limits import check_metadata_budget
from archivey.internal.logs import integrity as integrity_logger
from archivey.internal.name_encoding import NameFallback
from archivey.internal.naming import (
    emit_member_name_normalized,
    normalize_member_name,
    resolve_link_target_name,
)
from archivey.internal.open_site import OpenSite
from archivey.internal.overrides import override
from archivey.internal.password import (
    _PasswordCandidates,
    _PasswordCandidatesExhausted,
    mark_unverified_data,
    unverified_data_error,
    wrong_password_error,
)
from archivey.internal.password_confirm import (
    PASSWORD_CONFIRM_CHUNK_BYTES,
    PASSWORD_CONFIRM_MIN_VERIFIED_BYTES,
    PASSWORD_CONFIRM_PREFIX_BYTES,
    PasswordConfirmPlan,
    PasswordConfirmVerdict,
    plan_password_confirm,
    run_password_confirm_plan,
)
from archivey.internal.pe_resources import ProgramResources
from archivey.internal.resource_usage import ResourceUsageRecorder
from archivey.internal.source import ArchiveSource
from archivey.internal.streams.archive_stream import (
    ArchiveStreamImpl,
    MemberStreamParts,
    RewindWarning,
)
from archivey.internal.streams.crypto import (
    AES_BLOCK_SIZE,
    CRYPTO_PACKAGE,
    CRYPTO_REQUIREMENT,
    AesParams,
    _crypto_available,
    crypto_missing,
    note_crypto_use,
    open_aes_decrypt_stage,
    open_aes_decrypt_stream,
)
from archivey.internal.streams.respawn import RespawnStream
from archivey.internal.streams.streamtools import (
    DelegatingStream,
    ReadOnlyIOStream,
    SlicingStream,
    SolidBlockReader,
    read_exact,
)
from archivey.internal.streams.streamtools.binaryio import ask_resume_offset
from archivey.internal.streams.verify import (
    build_member_verifier,
    raised_from_corruption,
)
from archivey.internal.unix_mode import special_file_type
from archivey.internal.volumes import (
    REMOTE_VOLUMES_AS_LIST,
    JoinedViews,
)
from archivey.terminal import quoted
from archivey.types import (
    EXTRA_IS_FILE_COPY,
    EXTRA_IS_JUNCTION,
    EXTRA_IS_REPARSE_POINT,
    EXTRA_RAR_EXTRACT_VERSION,
    EXTRA_SPECIAL_FILE_TYPE,
    ArchiveFormat,
    ArchiveInfo,
    ArchiveInfoExtra,
    ArchiveMember,
    CompressionAlgorithm,
    CompressionMethod,
    CreateSystem,
    HashAlgorithm,
    MagicSignature,
    MemberExtra,
    MemberStreams,
    MemberType,
    MissingComponent,
    RarExtra,
    SpecialFileType,
)


def _single_disk_copy_note(program: str) -> str:
    return (
        f"Reading a member that {program} has to read, such as a compressed one, will "
        f"copy the whole archive to disk so {program} can read it."
    )


def _stream_volumes_disk_copy_note(program: str) -> str:
    return (
        f"Reading a member that {program} has to read, such as a compressed one, will "
        f"copy every volume to a temp directory so {program} can read them."
    )


def _no_cleanup() -> None:
    """A cleanup with nothing to remove."""


def _rar_member_copy_notes(
    source: ArchiveSource, limits: SpoolLimits, *, solid: bool, rolling: bool
) -> tuple[str, ...]:
    """Open-time caveat for a stream source of an archive read with ``unrar``.

    Each read ``unrar`` serves copies a synthetic archive (``rar.synthetic``), not
    the whole archive: one member's packed bytes, or for a ``solid`` archive its
    solid stream up to the member, and a few whole streams at a time for a pass.
    With ``rolling`` (``unrar`` reads rolling volumes, ``rar.rolling``), the copies
    that would be large or not fit are written as volumes, one on disk at a time.
    """
    if source.path is not None or source.volume_paths:
        return ()
    limit = limits.max_bytes
    volumes = (
        "written as RAR volumes instead, one file of up to "
        f"{_rolling_volume_bytes(limits)} bytes on disk at "
        "a time, and one volume is charged to SpoolLimits.max_bytes"
    )
    if solid:
        note = (
            "Reading a member that RARLAB unrar has to read, such as a compressed one, "
            "will copy the packed bytes of its solid stream, from the stream start up "
            "to that member, to disk so unrar can read them. Each stream is copied "
            "once, and again from its start when a read goes further in while an "
            "earlier read still holds the copy. "
        )
        whole = (
            "a member has an unknown compression version, a volume is missing, or a "
            "RAR 1.5-4 member passes 4 GiB."
        )
        if not rolling:
            note += (
                "A pass (stream_members(), extract_all()) copies whole solid streams "
                "a few at a time, up to 64 MiB of packed bytes or one larger stream, "
                "or the whole archive when that would be one run, " + whole
            )
        else:
            note += (
                f"A stream whose copy does not fit is {volumes}, from the stream "
                "start on each read. A pass (stream_members(), extract_all()) is "
                "written as volumes too when it would otherwise copy several runs of "
                "whole solid streams (more than 64 MiB of packed bytes, or more than "
                "one stream under a limit below 128 MiB) or a whole archive that "
                "does not fit; otherwise it copies the whole archive, and so does "
                "any pass where " + whole
            )
        what = "a solid stream"
        refused = (
            f"A copy that would pass SpoolLimits.max_bytes={limit} is refused instead "
            "of made."
        )
    else:
        note = (
            "Reading a member that RARLAB unrar has to read, such as a compressed one, "
            "will copy that member's packed bytes to disk so unrar can read them. "
        )
        if rolling:
            note += (
                "A member that packs more than 64 MiB, or more than "
                f"SpoolLimits.max_bytes has room for, is {volumes}. "
            )
        note += (
            "A pass (stream_members(), extract_all()) copies such members in batches of "
            "up to 64 MiB of packed bytes, and reading one member of a batch decodes "
            "the members before it in that batch. "
            "(A RAR 1.5-4 member split past 4 GiB with no 64-bit size fields copies "
            "the whole archive instead.)"
        )
        what = "a member"
        refused = (
            f"A member whose packed bytes pass SpoolLimits.max_bytes={limit} is "
            "refused instead of copied."
        )
    if rolling:
        refused = (
            f"Any other copy that would pass SpoolLimits.max_bytes={limit} is refused "
            "instead of made."
        )
    if limit is None:
        return (f"{note} The copy has no size limit (SpoolLimits.max_bytes=None).",)
    if limit == 0:
        return (
            _stream_copy_refused_note(
                "RARLAB unrar", f"SpoolLimits.max_bytes=0 allows no copy of {what}"
            ),
        )
    return (f"{note} {refused}",)


def _program_path(value: str | os.PathLike[str] | None) -> str | None:
    """A config program path as the ``str`` the finders take (the config stores one).

    The fields hold a ``str`` once constructed, but are annotated wider so that passing
    a ``Path`` type-checks at construction; this narrows the annotation back.
    """
    return None if value is None else os.fspath(value)


def _resolve_decompressor(
    choice: RarDecompressor,
    unrar_program: str | None = None,
    unar_program: str | None = None,
) -> RarDecompressor:
    """The program ``AUTO`` stands for: ``unrar`` when usable, else ``unar``.

    Neither found resolves to ``UNRAR``, so a data read raises the ``unrar``
    refusal it always has. Probing costs one identification run per binary per
    process, and a ``unar`` that identifies costs a second: a decode of a small RAR5
    archive written to a temp directory (``unar_rar5_probe_failure``). Each run is
    bounded by ``cli.PROBE_TIMEOUT_SECONDS``, so one ``unar`` can take up to twice
    that. The finders cache the answers.
    """
    if choice is not RarDecompressor.AUTO:
        return choice
    try:
        find_rarlab_unrar(unrar_program)
    except PackageNotInstalledError:
        pass
    else:
        return RarDecompressor.UNRAR
    try:
        find_unar(purpose=UNAR_PURPOSE, program=unar_program)
    except PackageNotInstalledError:
        return RarDecompressor.UNRAR
    return RarDecompressor.UNAR


_NO_DECOMPRESSOR_NOTE = (
    "RarOptions.decompressor is 'none', so no external program reads RAR "
    "member data. Reading a compressed member, an encrypted member archivey cannot "
    "decrypt itself, or a member split across volumes with a part missing, will be "
    "refused."
)


AUTO_CHOSE_UNAR_NOTE = (
    "RAR member data is read with unar because no RARLAB unrar or rar 6.0 or later was "
    "found. unar "
    "reads fewer archives than unrar, and a password is passed on its command line, "
    "where other local users can see it. Install unrar, or set "
    "RarOptions.decompressor to 'unrar', to avoid both."
)


# unar 1.10 reads an old-style set as far as ``.z99`` and no further: ``lsar``
# reports 901 volumes for a longer set, and the member is then short.
_UNAR_MAX_OLD_STYLE_VOLUMES = 901


def _restarts_decoder(info: RarMemberInfo) -> bool:
    """Whether a solid decode surely starts fresh at this member, for the password:
    compressed data with a clear solid flag (:func:`restarts_decoder`), in a member
    whose header passed its CRC. A damaged header (``damaged_header``) counts as no
    restart here, the cautious side for a password (one the read did not need at
    worst): its flag may be the damaged byte. A RAR 1.3-1.5 member's flag is
    already settled here (``_settle_rar15_solid``). :meth:`RarReader._lost_chain_error`
    asks where the decoder restarts and reads a damaged header's flag as written."""
    return restarts_decoder(info) and info.damaged_header is None


def _data_is_in_one_place(info: RarMemberInfo) -> bool:
    """Whether the member's packed data is one run starting at ``data_offset``.

    A part of a split member has a split flag set. Once the parser merges the parts,
    the member keeps the first part's ``data_offset`` and the total packed size, and
    ``spanned_volumes`` marks it: a read from ``data_offset`` would run past the first
    volume's part into the next header.
    """
    return not (info.split_before or info.split_after or info.spanned_volumes)


def _data_is_reachable(info: RarMemberInfo) -> bool:
    """Whether every packed byte of the member can be sliced out of the sources.

    Either one run (:func:`_data_is_in_one_place`) or every part of a member merged
    across volumes: ``data_parts``, with no part expected before the first or after
    the last.
    """
    return _data_is_in_one_place(info) or (
        bool(info.data_parts) and not info.split_before and not info.split_after
    )


def _stream_copy_refused_note(program: str, reason: str) -> str:
    return (
        f"Reading a member that {program} has to read, such as a compressed one, will "
        f"be refused: {program} reads only files, and {reason}. Members archivey "
        f"reads without {program}, such as stored, unencrypted ones, can still be "
        f"read."
    )


def _rar_stream_copy_cost_notes(
    source: ArchiveSource,
    limits: SpoolLimits,
    copy_size: int | None,
    program: str,
) -> tuple[str, ...]:
    """Open-time caveat when member data needs a filesystem path for the decompressor.

    A file source, or a joined set of files, gets no note here; the one file source that
    is copied, a prefixed file read with ``unar``, is known only after the parse and is
    noted then (see ``RarReader.__init__``). Both stream shapes get the same predictive
    caveat: the copy happens on the first read the decompressor has to serve, not at
    open. Keyed from the source's facts so a mixed set, whose file parts
    ``RarSpool._materialize_stream_volumes`` copies alongside the streams, is labelled
    as the streams it contains. ``program`` names the decompressor in the note.

    The caveat names the spool limit, so the caller reads the worst case at open.
    When the limit already decides the outcome — ``max_bytes=0``, or ``copy_size``
    (the copy's size, when known at open) over the limit — it says the read will be
    refused rather than promise a copy that cannot happen.
    """
    if source.path is not None:
        return ()
    if source.joined is not None:
        if source.volume_paths:
            return ()
        note = _stream_volumes_disk_copy_note(program)
        what = "every volume"
    else:
        note = _single_disk_copy_note(program)
        what = "the archive"
    return _bounded_copy_notes(
        note, what, "a stream source", limits, copy_size, program
    )


def _bounded_copy_notes(
    note: str,
    what: str,
    source_kind: str,
    limits: SpoolLimits,
    copy_size: int | None,
    program: str,
) -> tuple[str, ...]:
    """``note`` with the spool limit in force, or the refusal the limit decides at open.

    ``what`` names what is copied and ``source_kind`` what it is copied from, in the
    refusal's wording.
    """
    limit = limits.max_bytes
    if limit is None:
        return (f"{note} The copy has no size limit (SpoolLimits.max_bytes=None).",)
    if limit == 0:
        reason = f"SpoolLimits.max_bytes=0 allows no copy of {source_kind}"
        return (_stream_copy_refused_note(program, reason),)
    if copy_size is not None and copy_size > limit:
        reason = (
            f"a copy of {what} would be {copy_size} bytes, over "
            f"SpoolLimits.max_bytes={limit}"
        )
        return (_stream_copy_refused_note(program, reason),)
    return (
        (
            f"{note} An archive over SpoolLimits.max_bytes={limit} is refused instead "
            f"of copied."
        ),
    )


# rarfile / RAR host_os values (parser maps RAR5 Windows→2, Unix→3).
_RAR_HOST_OS_TO_CREATE_SYSTEM: dict[int, CreateSystem] = {
    0: CreateSystem.FAT,
    1: CreateSystem.OS2_HPFS,
    2: CreateSystem.WINDOWS_NTFS,
    3: CreateSystem.UNIX,
    4: CreateSystem.MACINTOSH,
    5: CreateSystem.BEOS,
}

# RAR host_os values used directly below; the same numbers key
# _RAR_HOST_OS_TO_CREATE_SYSTEM above (the parser maps RAR5 Windows->2, Unix->3).
_RAR_HOST_OS_WIN32 = 2
_RAR_HOST_OS_UNIX = 3
# Hosts whose creation-time slot is a birth time: MS-DOS, OS/2, Win32, Mac OS, BeOS.
# Listed, not derived from the map above: a host added there is not a birth-time host
# until someone says so, since its slot would otherwise flow into ``created``.
_RAR_BIRTH_TIME_HOSTS = frozenset({0, 1, _RAR_HOST_OS_WIN32, 4, 5})
_RAR_METHOD_MAX = 0x35  # RAR M5
_RAR5_XREDIR_WINDOWS_JUNCTION = 3


# Read step for the confirmation pass over a cut-short member's stored bytes
# (``RarReader._confirm_unsettled_plaintext``). Matches the verifier's own drain
# step; the pass is bounded by the member, which is bounded by the source.
_CONFIRM_CHUNK_BYTES = 64 * 1024
# Above this many packed bytes, a member of an archive on disk is read from the
# archive with an include mask rather than copied into a synthetic archive
# (openspec ``rar-synthetic-archives``, D1): copying 200 MiB took twice as long as
# decoding it. Below it the copy is cheaper than ``unrar``'s walk of every header.
_SYNTHETIC_IN_PLACE_THRESHOLD = 64 * 1024 * 1024
# The size of one rolling volume (``rar.rolling``). A copy over
# ``_SYNTHETIC_IN_PLACE_THRESHOLD`` packed bytes, or one over the spool limit, is fed
# to ``unrar`` this many bytes at a time instead, so only one volume is on disk.
# Measured: a volume switch costs 0.14 ms.
_ROLLING_VOLUME_BYTES = 16 * 1024 * 1024


@dataclass(slots=True)
class _PassRun:
    """Whole solid streams one ``unrar`` run of a stream-source pass reads.

    ``start`` is the first stream's first archive index, ``indices`` the members
    with packed data, ``packed`` their packed bytes.
    """

    start: int
    indices: list[int]
    packed: int


@dataclass(slots=True)
class _RestOutputs:
    """The outputs a solid pass reads after a member placed in its output failed
    its check: runs of whole solid streams, one at a time, each its own ``unrar``
    output cut from offset 0. So a run that decodes to another length than its
    headers say moves no member of a later run, and no read runs into a later run.

    The work stays linear in the archive however many streams are damaged. The
    streams are listed once (``groups``, with ``starts`` their first archive
    indices and ``index_of`` each parsed member's archive index by ``id``), so a
    move scans no member. And a run is copied only when a member is read from
    it, and is sized by ``RarReader._rest_run`` so that the streams a failure
    makes the pass copy again are fewer bytes than the runs read without one
    since the failure before it (``sound``): all the outputs together copy at
    most twice the packed bytes of the streams they cover.

    ``blocked_through`` is the last archive index a synthetic archive cannot hold
    or ``unrar`` would stop at (-1 when none): no output starts at or before it.
    ``run`` is the output being read, ``stop`` the archive index it ends before,
    ``after`` the position in ``groups`` of the next one, ``costs`` its members'
    dictionary costs and ``block`` its pipe once a member is read from it.
    """

    groups: list[_PassRun]
    starts: list[int]
    index_of: dict[int, int]
    blocked_through: int
    run: _PassRun | None = None
    stop: int = 0
    after: int = 0
    sound: int = 0
    costs: dict[int, _DictionaryCost] = field(default_factory=dict)
    block: SolidBlockReader | None = None


@dataclass(slots=True)
class _OtherOutput:
    """An ``open_fn`` a solid pass's ``plan`` answers for a member it placed in
    another output than the pass's own (``RarReader._drive_solid_pass``). The errors
    of that member's stream go to ``on_member_error``, as for a member placed by
    offset: its place there depends on the members before it in the same way."""

    open: Callable[[], BinaryIO]

    def __call__(self) -> BinaryIO:
        return self.open()


@dataclass(slots=True)
class _FoundPass:
    """How a solid pass reads the members salvage found past damage: runs over
    synthetic archives of whole found solid streams (:class:`_PassRun`), read back
    to back after the original archive's pipe, each found member's offset in that
    output by ``id`` of its parsed member, and the dictionary cost of reading up
    to it, by ``id`` of its listed member."""

    runs: list[_PassRun]
    offsets: dict[int, int]
    costs: dict[int, _DictionaryCost]


def _rolling_volume_bytes(limits: SpoolLimits) -> int:
    """The size of one rolling volume: :data:`_ROLLING_VOLUME_BYTES`, or half the
    spool limit when that is smaller, which leaves room for the copies a pass keeps
    beside it (a file copy's source)."""
    limit = limits.max_bytes
    if limit is None:
        return _ROLLING_VOLUME_BYTES
    return max(1, min(_ROLLING_VOLUME_BYTES, limit // 2))


def _pass_run_bytes(limits: SpoolLimits) -> int:
    """The packed bytes a run of several solid streams may hold.

    ``_SYNTHETIC_IN_PLACE_THRESHOLD``, so small streams share one ``unrar`` start;
    0 (one stream per run) when the spool limit leaves less than twice that, so a
    run never needs more of a small limit than its largest stream does.
    """
    limit = limits.max_bytes
    if limit is not None and limit < 2 * _SYNTHETIC_IN_PLACE_THRESHOLD:
        return 0
    return _SYNTHETIC_IN_PLACE_THRESHOLD


# Shared CompressionMethod tuples — many-member listing hits the same method byte
# (typically store / M1–M5) thousands of times; avoid per-member allocations.
# M0 is STORED; M1–M5 are CompressionAlgorithm.RAR with level = method - 0x30.
_STORED_COMPRESSION: tuple[CompressionMethod, ...] = (
    CompressionMethod(algo=CompressionAlgorithm.STORED),
)
_COMPRESSION_BY_METHOD: dict[int, tuple[CompressionMethod, ...]] = {
    _RAR3_M0: _STORED_COMPRESSION,
    **{
        method: (
            CompressionMethod(
                algo=CompressionAlgorithm.RAR,
                level=method - _RAR3_M0,
            ),
        )
        for method in range(_RAR3_M0 + 1, _RAR_METHOD_MAX + 1)
    },
}


class _DictionaryCost(NamedTuple):
    """What one read costs in dictionary memory, and which header the cost came from.

    ``count`` is compared against ``DecoderLimits.max_decoder_memory``. ``declared``
    is the dictionary behind ``count``, and ``declarer`` the archive index of the
    member whose header declared it. ``declarer`` is -1, and ``declared`` 0, when no
    header is behind the count: a member that uses no dictionary outside a solid
    ``unrar`` walk, or one ahead of every member that does. A count of 0 does not
    imply -1 (an empty compressed member is its own declarer). Both are for the
    refusal message: under ``unrar`` the count can be smaller than ``declared``, and
    in a solid archive, a shared mask or a pass the declarer can be another member.
    Compare two costs with :func:`_larger_cost`, not ``max``.
    """

    count: int
    declared: int
    declarer: int


_NO_DICTIONARY = _DictionaryCost(0, 0, -1)


def _chain_dictionary_cost(
    members: list[RarMemberInfo], span: range
) -> _DictionaryCost:
    """:func:`_unrar_dictionary_costs` for a synthetic archive holding ``span``.

    ``unrar`` decodes the chain from the stream start, so the window is the largest
    dictionary declared in it, capped at the bytes decoded to reach the target.
    """
    window = decoded = 0
    declarer = -1
    for index in span:
        info = members[index]
        if uses_no_dictionary(info):
            continue
        if info.dictionary_size > window or declarer < 0:
            window, declarer = info.dictionary_size, index
        decoded += info.file_size
    return _DictionaryCost(min(window, decoded), window, declarer)


def _larger_cost(a: _DictionaryCost, b: _DictionaryCost) -> _DictionaryCost:
    """The larger count, with the declaration behind that count."""
    return b if b.count > a.count else a


def _unrar_dictionary_costs(archive: RarArchive) -> list[_DictionaryCost]:
    """The dictionary bytes RARLAB ``unrar`` can touch to decode each member, in order.

    Measured with ``unrar`` 7.00 (``dev-docs/formats/rar.md`` §7). ``unrar`` sizes a
    nonsolid member's window to the smaller of its declared dictionary and its
    unpacked size, and the pages fill only as output is written. A 64 KiB member
    that declares 4 GiB stays near 8 MiB resident. In a solid archive the window
    only grows: ``unrar`` keeps the largest dictionary declared by any member it
    has decoded. It decodes every earlier member, across solid streams too. A
    member that starts a new stream still paid about 300 MiB for the 1 GiB window
    and 300 MB of data ahead of it. So the count for a solid member is the smaller
    of the largest dictionary declared up to and including it and the unpacked
    bytes of those members.

    The unpacked size is a header value, as the dictionary is. When it is too
    small, the reader's own size check stops reading at that size, and ``unrar``
    then blocks on the full pipe. So the bytes written, and so the pages touched,
    stay near the declared size. A stored member, a directory and a redirect use
    no dictionary (:func:`uses_no_dictionary`) and add nothing to the window or
    to the decoded bytes. In a nonsolid archive they count 0. In a solid one they
    count the window built ahead of them, because ``unrar`` decodes every earlier
    member to reach them: measured, a stored 64 KiB member behind a 300 MB member
    declaring 1 GiB took 314 MiB resident. The walk keys on the archive's MAIN
    solid flag, as ``unrar`` does: with it set and the member's own solid flag
    clear, the read still took 314 MiB; with it clear and the member's flag set,
    ``unrar`` decoded nothing ahead (47 MiB, the parent's own). ``rar -s`` writes
    both flags on every member after the first. The reader slices a stored member
    itself whatever its solid flag, unless it is encrypted or its encryption is
    unsettled: such a member reaches ``unrar`` by name and is charged its entry
    here. Any other stored member reaches ``unrar`` only inside a solid pass.
    A RAR3 symlink does count: its target is compressed data. That is why this walk
    does not use ``is_payload_file()`` as :meth:`RarReader._solid_prefix` does.
    """
    costs: list[_DictionaryCost] = []
    window = decoded = 0
    declarer = -1
    for index, info in enumerate(archive.members):
        if not archive.is_solid:
            costs.append(
                _NO_DICTIONARY
                if uses_no_dictionary(info)
                else _DictionaryCost(
                    min(info.dictionary_size, info.file_size),
                    info.dictionary_size,
                    index,
                )
            )
            continue
        if not uses_no_dictionary(info):
            if info.dictionary_size > window or declarer < 0:
                window, declarer = info.dictionary_size, index
            decoded += info.file_size
        costs.append(_DictionaryCost(min(window, decoded), window, declarer))
    return costs


def _copy_source(member: ArchiveMember) -> ArchiveMember | None:
    """The member a RAR5 file copy reads its bytes from, or ``None`` for any other
    member. A copy of a copy is refused when it is read (``_open_file_copy``)."""
    raw = member._raw
    if not isinstance(raw, RarMemberInfo) or not raw.is_file_copy():
        return None
    source = member.link_target_member
    if source is None or not isinstance(source._raw, RarMemberInfo):
        return None
    return None if source._raw.is_file_copy() else source


def has_stored_digest(raw: RarMemberInfo) -> bool:
    """Whether the header holds a digest of the member's data. RARLAB writers always
    store one for a file."""
    return raw.crc32 is not None or raw.blake2sp_hash is not None


def _unchecked_after_damage(raw: RarMemberInfo) -> bool:
    """Whether ``raw`` is a payload with no digest after a damaged header the walk
    followed in a solid archive (``RarMemberInfo.after_damaged_header``)."""
    return (
        raw.after_damaged_header is not None
        and raw.is_payload_file()
        and raw.file_size != 0
        and not has_stored_digest(raw)
    )


def _member_stream_size(member: ArchiveMember) -> int:
    """Unpacked size for a RAR payload member whose size is known.

    RAR headers always store ``file_size`` as ``int``, and a payload member
    (``RarMemberInfo.is_payload_file()``) lists it as ``size``, with one exception: a
    RAR5 member whose header leaves the size unknown on every part
    (``RarMemberInfo.size_unknown``) lists ``None``, and a verified read fills it in
    (:func:`_size_left_unknown`). A non-payload member may have no ``size`` either:
    an unknown RAR5 redirect is ``OTHER`` with none. Callers that can meet such a
    member test ``member.size`` first, or use :func:`_known_size_floor`; folding
    ``None`` into ``0`` here would treat "unknown length" as "empty". Reaching here
    with no size is a programming error.
    """
    size = member.size
    if size is None:
        raise AssertionError("a RAR member of unknown size reached a sized-only path")
    return size


def _probe_unknown_size(stream: BinaryIO, crc: int | None) -> PasswordConfirmVerdict:
    """Judge a candidate on a member of unknown size (:func:`_size_left_unknown`).

    ``plan_password_confirm`` needs the length, and reads a short output as a wrong
    key. Here the output may end anywhere, so the probe reads at most
    :data:`PASSWORD_CONFIRM_PREFIX_BYTES` and one byte more. When the output ends
    first, the probe has the whole member and its CRC32 (when stored untweaked)
    judges it; the program's exit status was already checked at that end. Otherwise
    the prefix is evidence only, as for a plan with no anchor in reach.
    """
    value = 0
    read = 0
    while read <= PASSWORD_CONFIRM_PREFIX_BYTES:
        chunk = stream.read(
            min(PASSWORD_CONFIRM_CHUNK_BYTES, PASSWORD_CONFIRM_PREFIX_BYTES + 1 - read)
        )
        if not chunk:
            if crc is None:
                return PasswordConfirmVerdict.INCONCLUSIVE
            if value != crc & 0xFFFFFFFF:
                return PasswordConfirmVerdict.REJECTED
            return (
                PasswordConfirmVerdict.CONFIRMED
                if read >= PASSWORD_CONFIRM_MIN_VERIFIED_BYTES
                else PasswordConfirmVerdict.INCONCLUSIVE
            )
        value = zlib.crc32(chunk, value)
        read += len(chunk)
    return PasswordConfirmVerdict.INCONCLUSIVE


def _share_unknown_copy_size(copy: ArchiveMember, source: ArchiveMember | None) -> None:
    """List a RAR5 file copy with its source's size when either size is unknown.

    A copy holds no data: its bytes are its source's. When the source's size is
    unknown (:func:`_size_left_unknown`), the copy lists no size either, whatever its
    own header says; when only the copy's header leaves its size unknown, it lists
    the source's. A read of the copy reads and fills the source, not the copy, so
    a copy that lists no size keeps none.
    """
    if source is None:
        return
    raw = copy._raw
    assert isinstance(raw, RarMemberInfo)
    if source.size is None or raw.size_unknown:
        copy.size = source.size


def _known_size_floor(member: ArchiveMember) -> int:
    """``member.size``, or ``0`` while it is unknown: for floors and estimates only.

    A re-decode floor (:meth:`RarReader._solid_prefix`) or a solid-run position for the
    re-decode record stays a floor when an unknown size counts as nothing. Never a
    pipe offset: that needs the real size (:meth:`RarReader._drive_solid_pass`).
    """
    return 0 if member.size is None else member.size


def _size_left_unknown(info: RarMemberInfo) -> bool:
    """Whether ``info`` lists ``size=None``: a payload file no header part sizes.

    A RAR5 hard link or file copy whose header leaves its size unknown counts too:
    it packs no bytes, so nothing sizes it. A file copy whose source is known then
    lists the source's size (:func:`_share_unknown_copy_size`). A hard link does
    not borrow its target's: the shared listing code resolves hard-link targets
    for every format after this reader has typed the members, so ``None`` stays.

    RAR5 marks such a part with the "unpacked size unknown" flag, and the parse
    settles the flag when a later part, or a plaintext stored member's packed size,
    gives the size (``rar.headers._settle_unknown_stored_size``). What is left is a
    compressed or encrypted member whose every part kept the flag. No known writer
    leaves one (``rar a -v -si`` sizes the last part), so it is a crafted archive's.
    Its header value (``0x7FFFFFFF7FFFFFFF`` from ``rar -si``) is a placeholder, not a
    size. As ZIP and the single-file formats do, the member lists no size and a
    verified read fills it in. ``unrar`` and ``unar`` decode such a member to the end
    of its data, so a read needs no size.

    The header value stays on ``RarMemberInfo.file_size``. The dictionary-memory
    estimates (:func:`_unrar_dictionary_costs`) still use it: it is larger than any
    dictionary, so the estimate becomes the declared dictionary, the upper bound.
    """
    return info.size_unknown and (info.is_payload_file() or info.is_hardlink_or_copy)


def _presented_filename(info: RarMemberInfo) -> str:
    """Archive path, or WinRAR/``unrar`` ``path;n`` for file-version history."""
    if info.is_file_version_history():
        assert info.file_version is not None
        return f"{info.filename};{info.file_version}"
    return info.filename


def _compression_for(info: RarMemberInfo) -> tuple[CompressionMethod, ...]:
    cached = _COMPRESSION_BY_METHOD.get(info.compress_type)
    if cached is not None:
        return cached
    # Outside M0–M5: UNKNOWN with no level. ``level`` is the M1–M5 method-byte
    # offset (1–5), not ``method - 0x30`` for an arbitrary byte.
    return (CompressionMethod(algo=CompressionAlgorithm.UNKNOWN),)


def _crc_is_tweaked(info: RarMemberInfo) -> bool:
    enc = info.file_encryption
    if enc is None:
        return False
    return bool(enc.flags & RAR5_XENC_TWEAKED)


def _member_hashes(info: RarMemberInfo) -> dict[HashAlgorithm, bytes]:
    """Plaintext digests safe for member verification without a HashKey.

    When ``RAR5_XENC_TWEAKED`` / ``HASHMAC`` (0x02) is set, the stored CRC32 and
    BLAKE2sp are key-tweaked (``ConvertHashToMAC``) and must not be compared to the
    plaintext digest. Those values are stashed in ``member.extra`` and verified via
    forward-transform when a password is available (see
    :meth:`RarReader._tweaked_verify_spec`).

    A **RAR5 redirect** member (symlink, hard link, file copy) surfaces no digest at all.
    It keeps its target in a header field and stores *no data stream*, so its CRC32 field
    covers zero bytes — and ``crc32(b"") == 0``, which RARLAB duly writes. That value is
    correct about nothing: every RAR5 symlink in existence carries ``0x00000000``, so it
    neither describes the member (``size`` is the target's length while the digest covers
    0 bytes) nor distinguishes one link from another. Reporting it would make
    ``member.hashes`` mean something different in RAR than in every other format, against
    the no-surprises rule — and the founding "hashes without decompression" use case
    reads exactly this field.

    **RAR4 is deliberately unaffected**, and the difference is why this keys on the
    redirect rather than on the member type: RAR3/4 store a symlink's target *as the
    member's data*, so ``compress_size`` is the target length and the CRC32 is a real
    digest of it — the same thing ZIP and 7z record. Dropping that would lose a
    meaningful value.

    A member whose encryption record is damaged (``encryption_damaged``) surfaces none
    either: the flag that says whether its digests are key-tweaked was in that record.
    """
    hashes: dict[HashAlgorithm, bytes] = {}
    if info.file_redir is not None or info.encryption_damaged:
        return hashes
    tweaked = _crc_is_tweaked(info)
    if info.crc32 is not None and not tweaked:
        hashes[HashAlgorithm.CRC32] = crc32_digest(info.crc32)
    if info.blake2sp_hash is not None and not tweaked:
        hashes[HashAlgorithm.BLAKE2SP] = info.blake2sp_hash
    return hashes


def _rar_special_file_type(info: RarMemberInfo) -> SpecialFileType | None:
    """The stored special type (device, FIFO, socket) of a Unix-host entry, or ``None``."""
    if info.host_os != _RAR_HOST_OS_UNIX or info.mode is None:
        return None
    return special_file_type(info.mode)


def _rar_member_extra_and_link(
    info: RarMemberInfo,
) -> tuple[MemberExtra, str | None]:
    """Build ``ArchiveMember.extra`` and the link target (or a file copy's source)."""
    extra = MemberExtra()
    link_target: str | None = None
    special = _rar_special_file_type(info)
    if special is not None:
        # Whatever type ``_member_type`` gives the entry (a file copy is a FILE even
        # though it carries a redirect), the key records what the mode said (DR-25).
        extra[EXTRA_SPECIAL_FILE_TYPE] = special
    if info.file_redir is not None and not info.has_unknown_redirect():
        link_target = _rar5_redirect_target(info.file_redir)
        if info.is_file_copy():
            extra[EXTRA_IS_FILE_COPY] = True
        if info.file_redir[0] in _RAR5_XREDIR_REPARSE_POINTS:
            extra[EXTRA_IS_REPARSE_POINT] = True
        if info.file_redir[0] == _RAR5_XREDIR_WINDOWS_JUNCTION:
            extra[EXTRA_IS_JUNCTION] = True
    # Pure; re-derived here rather than threaded through the ``_to_member`` split
    # (``is_current`` and the tweaked-digest diagnostic each call the same
    # predicates independently).
    if info.is_file_version_history():
        assert info.file_version is not None
        extra[RarExtra.FILE_VERSION] = info.file_version
    if info.extract_version is not None:
        extra[EXTRA_RAR_EXTRACT_VERSION] = info.extract_version
    if _crc_is_tweaked(info):
        # Stored digests are key-tweaked; keep them out of ``hashes`` (see
        # ``_member_hashes``) but expose the raw values for callers / forward-verify.
        if info.crc32 is not None:
            extra[RarExtra.TWEAKED_CRC32] = info.crc32
        if info.blake2sp_hash is not None:
            extra[RarExtra.TWEAKED_BLAKE2SP] = info.blake2sp_hash
    return extra, link_target


def _rar_created(info: RarMemberInfo) -> datetime | None:
    """The member's birth time: the creation slot, when ``host_os`` stores one there.

    A Unix writer (RAR3 Unix; the parser maps RAR5 Unix to 3) fills the slot from
    st_ctime, which ``created`` never holds. Win32 and the other RAR3 hosts store a
    birth time. An unknown ``host_os`` says neither, so it gets None too.
    """
    if info.host_os in _RAR_BIRTH_TIME_HOSTS:
        return info.ctime
    return None


def _rar_ctime(info: RarMemberInfo) -> datetime | None:
    """The creation slot when it is not ``created``: a Unix or unknown ``host_os``."""
    if info.host_os in _RAR_BIRTH_TIME_HOSTS:
        return None
    return info.ctime


def _rar5_name_is_utf8(raw: bytes | None) -> bool:
    """Whether a RAR5 name's bytes are UTF-8 as RARLAB's ``WideToUtf`` writes it: each
    character is a shortest-form sequence of one to four bytes, for any value below
    0x200000. That is strict UTF-8 plus two forms no strict decoder takes: a lone
    surrogate in three bytes (WinRAR, from an NTFS name that holds one), and a value
    above U+10FFFF in four bytes (RAR for Unix keeps such a name's bytes when the
    locale decodes them, as glibc's UTF-8 does). A surrogate pair in two 3-byte
    sequences (CESU-8) is not one: ``WideToUtf`` joins a valid pair into one 4-byte
    sequence first. A member with no stored name has nothing to check."""
    if raw is None:
        return True
    return _WIDE_TO_UTF.fullmatch(raw) is not None and _CESU_PAIR.search(raw) is None


# One shortest-form sequence per character, for values below 0x200000 (surrogates
# included). CESU pairs are refused apart, so this stays a plain grammar.
_WIDE_TO_UTF = re.compile(
    rb"(?:[\x00-\x7f]|[\xc2-\xdf][\x80-\xbf]|\xe0[\xa0-\xbf][\x80-\xbf]"
    rb"|[\xe1-\xef][\x80-\xbf]{2}|\xf0[\x90-\xbf][\x80-\xbf]{2}"
    rb"|[\xf1-\xf7][\x80-\xbf]{3})*"
)
_CESU_PAIR = re.compile(rb"\xed[\xa0-\xaf][\x80-\xbf]\xed[\xb0-\xbf][\x80-\xbf]")


def _is_strict_utf8(raw: bytes | None) -> bool:
    """Whether ``raw`` decodes as strict UTF-8 (a missing name counts as one)."""
    if raw is None:
        return True
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _timestamp_field_name(info: RarMemberInfo, slot: str) -> str:
    """The ``ArchiveMember`` field a parser time slot would have filled.

    The creation slot is ``created`` or ``ctime`` by ``host_os``, as in
    :func:`_rar_created`. That field may still hold a value from another record, such
    as a later valid RAR5 time record.
    """
    if slot == "ctime":
        return "created" if info.host_os in _RAR_BIRTH_TIME_HOSTS else "ctime"
    return {"mtime": "modified", "atime": "accessed"}[slot]


def _batch_password_key(info: RarMemberInfo) -> Hashable:
    """What an encrypted member's password is known by, equal for members that one
    password reads, or ``None`` when nothing in its header says.

    ``rar`` writes one salt per archiving run, which has one password. In RAR5 the
    record's PswCheck then tells whether a password is that one. RAR 1.5-4 has only
    the salt, so its password is confirmed by decoding a member that has it
    (:meth:`RarReader._batch_password`).
    """
    enc = info.file_encryption
    if enc is not None:
        if not _psw_check_usable(enc):
            return None
        return enc.salt, enc.kdf_count, enc.check_value
    return info.rar3_salt


def _psw_check_usable(enc: RarEncryptionInfo) -> bool:
    """Whether ``enc`` carries a PswCheck that can tell a right password from a wrong one.

    Mirrors the shape test :func:`rar.rar5._check_rar5_password` applies before it
    derives a key: twelve bytes whose last four are the SHA-256 prefix of the first
    eight. RAR4 records and a damaged check have none, and a candidate cannot be
    judged before ``unrar`` runs. It does not mirror that function's ``kdf_count``
    bound: a usable check with an out-of-range cost still reaches the check, which
    raises ``CorruptionError`` for the member rather than deriving at that cost.
    """
    check = enc.check_value
    return (
        check is not None
        and len(check) == 12
        and hashlib.sha256(check[:8]).digest()[:4] == check[8:]
    )


def _plain_unrar_text(raw: RarMemberInfo, *, rar5: bool, name_max: int) -> str | None:
    """``raw``'s name as ``unrar`` reads it, when that reading is plain text.

    ``None`` when the name does not decode cleanly (RAR5 bytes that are not UTF-8,
    an 8-bit RAR 1.5-4 name that is not ASCII, a Unicode name with a lone surrogate)
    or when ``unrar`` would change it before comparing it with a mask: a ``\\``
    (RAR5), a NUL or ``:``, a leading ``/``, or an empty, ``.`` or ``..`` component.
    A RAR 1.5-4 ``\\`` is a separator and reads as ``/``. A RAR5 history row gets
    its ``;n`` suffix, as ``unrar -ver`` names it; a RAR 1.5-4 one already stores it
    in the name (as :func:`rar.synthetic.placeholder_mask` assumes). A name, with
    that suffix, longer than ``name_max`` UTF-16 units
    (:func:`rar.unrar.unrar_plain_name_max`) is not plain: ``unrar`` keeps only a
    prefix of it.
    """
    stored = raw.orig_filename
    if stored is None:
        return None
    try:
        if rar5:
            text = stored.decode("utf-8")
            if "\\" in text:
                return None
        elif raw.rar3_unicode_name is not None:
            text = raw.rar3_unicode_name
            text.encode("utf-8")  # a lone surrogate raises
            text = text.replace("\\", "/")
        else:
            text = stored.decode("ascii").replace("\\", "/")
    except UnicodeError:
        return None
    if "\0" in text or ":" in text or text.startswith("/"):
        return None
    if any(part in ("", ".", "..") for part in text.rstrip("/").split("/")):
        return None
    if rar5 and raw.is_file_version_history():
        text = f"{text};{raw.file_version}"
    if len(text.encode("utf-16-le")) // 2 > name_max:
        return None
    return text


def _fold(text: str) -> str:
    """``text`` folded both ways, ``upper()`` then ``casefold()``: two names Windows
    ``unrar`` upper-cases alike (``ı`` and ``i`` both become ``I``) fold alike, and so
    do two that only ``casefold`` joins (``ß`` and ``ss``)."""
    return text.upper().casefold()


def _mask_key(text: str) -> str:
    """``text`` as two names compare for a mask: NFC, then :func:`_fold`. Windows
    ``unrar`` precomposes a Unix-host name before it compares it, so the NFC and NFD
    forms of one name select each other's members there. Elsewhere the join is only
    conservative: it can only take names out of the plain set, and such a member
    gets a synthetic copy."""
    return _fold(unicodedata.normalize("NFC", text))


def _printable_ascii(text: str) -> bool:
    return all(" " <= char <= "~" for char in text)


def _windows_plain(text: str, *, loose_directories: bool) -> bool:
    """Whether a mask of ``text`` selects its member alone in Windows ``unrar``.

    A name that is not NFC is not: ``unrar`` compares its NFC form with the mask.
    A name with a directory is not either when ``loose_directories``: some name in
    the archive has a directory that is not printable ASCII. ``unrar`` compares the
    directory part with ``CompareStringW``, which ignores some code points and
    joins canonical equivalents, so such a directory can equal another one,
    printable ASCII included, that differs here (``ab`` and ``a`` U+00AD ``b``)
    (:func:`unrar_matches_names_as_windows`).
    """
    if unicodedata.normalize("NFC", text) != text:
        return False
    return not (loose_directories and "/" in text)


def _plain_unrar_masks(
    members: list[ArchiveMember],
    *,
    rar5: bool,
    non_ascii: bool,
    windows: bool,
    name_max: int,
) -> dict[int, str]:
    """The members an ``-n`` mask on the original archive selects alone, by
    ``id(member)``, with the mask text for each.

    Empty when any name in the archive is not plain (:func:`_plain_unrar_text`):
    then ``unrar``'s reading of some name is not archivey's, and no mask is trusted
    to select one member. Otherwise a member is listed when its name has no ``*``
    or ``?`` and no component ending in ``.`` (so no wildcard and no dot rule), is
    ASCII unless ``non_ascii`` (:func:`unrar_mask_carries_non_ascii`), and no other
    name equals it or starts with it plus ``/``, compared after :func:`_mask_key`
    (Windows ``unrar`` precomposes and folds case with ``towupper``). With
    ``windows`` (:func:`unrar_matches_names_as_windows`) a member is listed only
    when :func:`_windows_plain` accepts its name too. History
    rows count against every row, as ``unrar -ver`` lists them all; a current row
    counts against the current rows, which ``unrar`` lists without ``-ver``.
    """
    texts: list[tuple[ArchiveMember, RarMemberInfo, str]] = []
    for member in members:
        raw = member._raw
        if not isinstance(raw, RarMemberInfo):
            continue
        text = _plain_unrar_text(raw, rar5=rar5, name_max=name_max)
        if text is None:
            return {}
        texts.append((member, raw, text.rstrip("/")))

    def counts(rows: list[str]) -> dict[str, int]:
        # Each name, and each directory prefix of one, as a mask would see it.
        found: dict[str, int] = {}
        for text in rows:
            parts = _mask_key(text).split("/")
            for end in range(1, len(parts) + 1):
                key = "/".join(parts[:end])
                found[key] = found.get(key, 0) + 1
        return found

    # Without ``-ver`` unrar lists the current rows; with it, every row.
    current = counts([t for _, raw, t in texts if not raw.is_file_version_history()])
    every = counts([t for _, _, t in texts])
    loose_directories = windows and not all(
        _printable_ascii(t.rpartition("/")[0]) for _, _, t in texts
    )
    plain: dict[int, str] = {}
    for member, raw, text in texts:
        found = every if raw.is_file_version_history() else current
        if (
            (non_ascii or text.isascii())
            and "*" not in text
            and "?" not in text
            and not any(part.endswith(".") for part in text.split("/"))
            and found[_mask_key(text)] == 1
            and (
                not windows or _windows_plain(text, loose_directories=loose_directories)
            )
        ):
            plain[id(member)] = text
    return plain


@contextmanager
def _close_on_error(owned: BinaryIO) -> Generator[None, None, None]:
    """Close ``owned`` if the block raises.

    ``owned`` is the stream built before the block; what the block builds on top of it
    is not closed, so wrap each new outermost stream in its own block.
    """
    try:
        yield
    except BaseException:
        owned.close()
        raise


class _UnrarOwnedStream(ProcessOutputStream):
    """Stdout wrapper that terminates the owning ``unrar`` process on close.

    On close it maps ``unrar``'s exit code (RARLAB) to a typed error so a corrupt,
    truncated, or wrong-password member surfaces honestly instead of a silent short
    read. When *we* terminate the process (early close / teardown) the return code
    is negative and no error is raised. A signal that ends ``unrar`` after it closed
    its output came from elsewhere (or was a crash), and maps to
    ``ResourceLimitError`` / ``ReadError`` (:func:`signal_exit_error`), never to a
    truncation the digest check would otherwise report. ``named_member``
    distinguishes a per-member open (``-n`` mask) — where "no files matched" (code 10)
    means the member could not be read — from the solid ALL-pipe, where an empty match
    is not an error.

    ``has_verifiable_hash`` suppresses the corruption/no-match mapping (codes 2/3/10):
    when the member carries a CRC32/BLAKE2sp that archivey verifies itself, that check
    is authoritative, and some legacy archives (e.g. RAR 1.5) make ``unrar`` report a
    spurious CRC error (exit 3) while emitting correct, verified data. A wrong-password
    exit (11) always maps — it means no usable data regardless of any stored hash.

    RAR4 often reports exit 3 (CRC) instead of 11 for a missing/wrong password, with
    empty stdout. After verify's short-before-digest preference that would otherwise
    surface only as ``TruncatedError`` (0 of N) while ``has_verifiable_hash`` suppresses
    the CRC exit. When ``password_in_doubt`` says that nothing confirmed the password
    (:meth:`RarReader._password_in_doubt`) and we read zero plaintext bytes, map exit
    2/3 to ``EncryptionError``. It is asked when the exit code is mapped.

    ``holds_undecryptable`` says, when it is asked then, that the archive of a pass
    lists a member whose encryption record is damaged. ``unrar`` fails on it whatever
    the password (exit 11 in 7.00, exit 2 in 7.23), and the listing reports the damage.
    A run that does not hold that member ignores the code too, which loses nothing: each
    member of a pass is still checked against its own length and digest.

    Exit mapping runs on the **empty/completing read** when the process has already
    exited (ADR 0014 eager-finalize parity), so ``archive.read()`` / a completing
    ``read()`` see ``EncryptionError`` on the read path rather than only from
    ``close()``. ``close()`` still maps if the empty-read path never ran (early stop).
    """

    def __init__(
        self,
        stdout: BinaryIO,
        proc: subprocess.Popen[bytes],
        *,
        named_member: bool = False,
        has_verifiable_hash: bool = False,
        password_in_doubt: Callable[[], bool] | None = None,
        holds_undecryptable: Callable[[], bool] | None = None,
    ) -> None:
        self._named_member = named_member
        self._holds_undecryptable = holds_undecryptable
        self._has_verifiable_hash = has_verifiable_hash
        self._password_in_doubt = password_in_doubt
        self._saw_eof = False
        super().__init__(stdout, proc)

    @override
    def _at_eof(self) -> None:
        self._saw_eof = True
        super()._at_eof()

    @override
    def tell(self, /) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        # The inner is a pipe, whose tell() raises ESPIPE. Every byte goes through
        # read() (readinto_passthrough is off), so the count is the position.
        return self._bytes_read

    @override
    def _raise_for_returncode(self, rc: int) -> None:
        """Map an unrar exit code to an archivey error, or return quietly."""
        # RARLAB unrar exit codes: 11 bad password, 3 CRC/corrupt data, 2 fatal
        # error, 8 out of memory, 10 no files matched, 255 user break. Codes 0 (success)
        # and 1 (warning) pass.
        if rc < 0:
            # A signal. Before end of file it is archivey's doing: close stopped a
            # program that was still writing, or the pipe it closed ended it. After
            # end of file something else ended unrar (the out-of-memory killer, an
            # operator) or it crashed; either way the pipe was cut short, and the
            # digest check below would call that a truncated archive.
            if self._saw_eof:
                raise signal_exit_error("unrar", rc)
            return
        if rc == 255 and self._saw_eof:
            # ``USER_BREAK``: unrar catches SIGINT and SIGTERM and exits 255, so a
            # stop from outside arrives as this code rather than as a signal.
            raise ReadError(
                "unrar was stopped from outside (exit 255, user break) while reading "
                "data; the archive may be valid, so try reading it again."
            )
        if rc == 8:
            # ``RARX_MEMORY``: it could not allocate, most often the dictionary. Never
            # archivey's doing, so it counts before end of file too.
            raise ResourceUnavailableError(
                "unrar ran out of memory (exit 8) while reading data; the archive may be "
                "valid, so read it again with more memory available."
            )
        if (
            rc in (2, 3, 11)
            and self._holds_undecryptable is not None
            and self._holds_undecryptable()
        ):
            return
        if rc == 11:
            raise EncryptionError("Incorrect RAR password or encrypted member")
        # RAR4 wrong/missing password: often exit 3 + empty stdout, not exit 11.
        # Ambiguity: a genuinely corrupt (not password-related) encrypted member that
        # also yields empty stdout + exit 2/3 is mislabeled EncryptionError here, when
        # nothing confirmed the password. We accept that bias — for an encrypted member
        # producing zero plaintext, "wrong password" is the far more common cause and
        # the actionable one (a caller cannot distinguish, or make progress, without
        # the correct password anyway). unrar exposes no reliable signal to separate
        # the two; narrow this if one appears. A confirmed password is not the cause.
        in_doubt = (
            rc in (2, 3)
            and self._password_in_doubt is not None
            and self._password_in_doubt()
        )
        if in_doubt and self._bytes_read == 0:
            raise EncryptionError("Incorrect RAR password or encrypted member")
        if self._has_verifiable_hash:
            # archivey verifies this member's CRC32/BLAKE2sp itself; that check is
            # authoritative, so ignore unrar's (sometimes spurious) corruption codes.
            return
        if in_doubt:
            raise unverified_data_error(
                f"unrar reported a fatal or CRC error (exit {rc}) reading member data: "
                "the password may be wrong, or the data damaged"
            )
        if rc in (2, 3):
            raise CorruptionError(
                f"unrar reported a fatal or CRC error (exit {rc}) reading member data"
            )
        if rc == 10 and self._named_member:
            raise CorruptionError(
                "unrar found no matching member (exit 10); the member could not be read"
            )


class _SolidPassPipe(ReadOnlyIOStream):
    """A pass's output from several ``unrar`` runs, read back to back: for a solid
    pass over a stream source, one run per run of whole solid streams
    (:class:`_PassRun`), each on a synthetic archive of that run alone.

    ``next_run`` starts the next run, or returns ``None`` after the last. A run's
    file is removed as soon as its output ends, so one run is on disk at a time.
    A run that fails to start, or whose read raises, ends the pipe for good:
    starting the run after it would hand its bytes to the failed run's offsets.
    Later reads return ``b""``, so the members after it come up short, as they do
    when the single pipe over the original archive fails.
    """

    def __init__(
        self, next_run: Callable[[], tuple[BinaryIO, Callable[[], None]] | None]
    ) -> None:
        # Before the base constructor, so close() can read them if that raises.
        self._next_run = next_run
        self._current: BinaryIO | None = None
        self._cleanup: Callable[[], None] | None = None
        self._done = False
        super().__init__()

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        if n == 0:
            return b""
        while True:
            if self._done:
                return b""
            try:
                if self._current is None:
                    run = self._next_run()
                    if run is None:
                        self._done = True
                        return b""
                    self._current, self._cleanup = run
                data = self._current.read(n)
                if data:
                    return data
                # The run's end: its exit code is mapped on that empty read.
                self._finish()
            except BaseException:
                self._done = True
                self._finish()
                raise

    def _finish(self) -> None:
        current, cleanup = self._current, self._cleanup
        self._current = self._cleanup = None
        try:
            if current is not None:
                current.close()
        finally:
            if cleanup is not None:
                cleanup()

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._finish()
        finally:
            self._done = True
            super().close()


@dataclass(slots=True)
class _NonsolidBatch:
    """Members of a nonsolid archive one ``unrar`` run of a pass reads together.

    ``indices`` are archive indices, ``sizes`` their unpacked sizes (the bytes
    ``unrar`` prints for each) and ``crcs`` their CRC32s. ``tainted`` is the first
    position whose output did not match its CRC32 or length, or 0 when the run
    could not be made: from there on the batch's output is not trusted to line up,
    and the members after it are read on their own.

    ``key`` is ``None`` for plaintext members, else the encryption record they share
    (:func:`_batch_password_key`): one password reads them all. ``crc_transforms``
    then holds, for each member whose stored CRC32 was tweaked with that password,
    what turns the CRC32 of its bytes into the stored one; it is filled when the run
    starts.
    """

    indices: list[int]
    sizes: list[int]
    crcs: list[int]
    packed: int
    key: Hashable = None
    tainted: int | None = None
    crc_transforms: dict[int, Callable[[bytes], bytes]] = field(default_factory=dict)

    def crc_matches(self, position: int, crc: int) -> bool:
        transform = self.crc_transforms.get(position)
        if transform is not None:
            return transform(crc32_digest(crc)) == crc32_digest(self.crcs[position])
        return crc == self.crcs[position]


class _CheckedRun(ReadOnlyIOStream):
    """One batch's ``unrar`` output, checked member by member against the plan.

    Each member's bytes are checked against its CRC32 as they pass, whether a
    member stream reads them or the block skips them, and the first member that
    does not match, or a run that ends early, marks the batch
    (:attr:`_NonsolidBatch.tainted`): the members after it are then read on their
    own. Nothing is made up: a run that ends early reads short, so the member
    being read raises :class:`TruncatedError` as its own ``open()`` does, and output
    past the last member raises :class:`CorruptionError` on the read that
    completes it. Output past an earlier member moves the ones after it, which then
    fail their CRC32. ``inner`` is ``None`` for a run that could not be made: it
    reads nothing, tainted from the start.
    """

    def __init__(self, inner: BinaryIO | None, batch: _NonsolidBatch) -> None:
        # Before the base constructor, so close() can read them if that raises.
        self._inner = inner
        self._batch = batch
        self._position = 0
        self._left = batch.sizes[0] if batch.sizes else 0
        self._crc = 0
        self._ended = inner is None
        if inner is None:
            batch.tainted = 0
        super().__init__()
        self._settle()

    def _settle(self) -> None:
        """Close the checks of every member whose bytes have all passed."""
        batch = self._batch
        while self._left == 0 and self._position < len(batch.sizes):
            if batch.tainted is None and not batch.crc_matches(
                self._position, self._crc
            ):
                batch.tainted = self._position
            self._position += 1
            self._crc = 0
            if self._position < len(batch.sizes):
                self._left = batch.sizes[self._position]

    def _read_inner(self, n: int) -> bytes:
        assert self._inner is not None
        try:
            return self._inner.read(n)
        except Exception:  # noqa: BLE001 - the members read alone report it
            # A run that fails part-way (unrar died, a bad exit) ends here; the
            # member being read comes up short, the rest are read one at a time.
            return b""

    @override
    def read(self, n: int = -1, /) -> bytes:
        self._checkClosed()
        batch = self._batch
        if n == 0 or self._ended or self._position >= len(batch.sizes):
            return b""
        want = self._left if n is None or n < 0 else min(n, self._left)
        data = self._read_inner(want)
        if not data:
            # Ended early: this member is short, so nothing after it lines up.
            self._ended = True
            if batch.tainted is None:
                batch.tainted = self._position
            return b""
        self._crc = zlib.crc32(data, self._crc)
        self._left -= len(data)
        last = self._position == len(batch.sizes) - 1
        self._settle()
        if last and self._left == 0 and self._read_inner(1):
            self._ended = True
            if batch.tainted is None:
                batch.tainted = len(batch.sizes) - 1
            raise CorruptionError(
                "Decompressed content exceeds its declared size of "
                f"{batch.sizes[-1]} bytes."
            )
        return data

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            if self._inner is not None:
                self._inner.close()
        finally:
            super().close()


class _RollingRead:
    """A read whose ``unrar`` runs are fed rolling volumes (``rar.rolling``): no file
    is kept between runs, and each run writes its members again from the source.

    ``entries`` makes the members of one run, in order; ``mask`` names the member
    to print (``None``: the only one); ``solid`` says the members form a solid
    chain. Taken where a copy would be whole: a member over
    ``_SYNTHETIC_IN_PLACE_THRESHOLD`` packed bytes that is not read in place, or a
    solid chain the spool limit has no room to keep.
    """

    def __init__(
        self,
        entries: Callable[[], Iterable[SyntheticMember]],
        mask: str | None,
        *,
        solid: bool,
    ) -> None:
        self.entries = entries
        self.mask = mask
        self.solid = solid

    def close(self) -> None:
        """Nothing to remove: each run's stream removes its own volumes."""


class _RollingUnrarStream(_UnrarOwnedStream):
    """``unrar``'s output from rolling volumes: it also owns the volumes, the thread
    that feeds them, and their spool charge.

    A failure of the thread (the source ended early, a disk error, a question it
    does not answer) stopped ``unrar``, so it is raised in place of the exit status.

    Closing waits for the thread for up to :attr:`_FEEDER_WAIT` seconds (forever with
    ``None``: the thread reads a seekable source, which answers); a thread still
    writing a volume then removes the volumes itself when it returns.
    """

    _FEEDER_WAIT: float | None = None

    def __init__(
        self,
        stdout: BinaryIO,
        proc: subprocess.Popen[bytes],
        feeder: VolumeFeeder,
        volumes: RollingVolumes,
        release: Callable[[], None],
        on_read: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        self._feeder = feeder
        self._volumes = volumes
        self._release = release
        # Only the feeder thread reads the archive's source here, so each read of
        # the output delivers the ``on_source_read`` report that came due there.
        self._on_read = on_read
        super().__init__(stdout, proc, **kwargs)

    @override
    def read(self, n: int = -1, /) -> bytes:
        data = super().read(n)
        if self._on_read is not None:
            self._on_read()
        return data

    @property
    def feeder(self) -> VolumeFeeder:
        """The thread that writes the volumes and answers ``unrar``'s prompts."""
        return self._feeder

    @override
    def _raise_for_returncode(self, rc: int) -> None:
        error = self._feeder.error
        if error is not None:
            raise error
        super()._raise_for_returncode(rc)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            super().close()
        finally:
            # unrar is gone, so its stderr ends and the thread returns; it may first
            # finish the volume it is writing.
            self._feeder.close_after(self._remove_volumes, timeout=self._FEEDER_WAIT)

    def _remove_volumes(self) -> None:
        try:
            self._volumes.close()
        finally:
            self._release()


# What one read's ``unrar`` runs use: ``mask`` and ``close()``, and ``path()`` for a
# file kept between runs.
_SyntheticRead = _SyntheticFile | _SolidRead | _RollingRead


class _ClosesSyntheticFile(DelegatingStream):
    """A member stream that removes its synthetic archive once it closes."""

    def __init__(self, inner: BinaryIO, synthetic: _SyntheticRead) -> None:
        # Before the base constructor, so close() can read it if that raises.
        self._synthetic = synthetic
        super().__init__(inner)

    def nearest_resume_offset(self, target: int) -> int | None:
        # The member's verifier asks whether a forward seek decodes what it skips;
        # this layer changes nothing about that, so the answer is the inner's.
        return ask_resume_offset(self._inner, target)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            super().close()
        finally:
            # Unset only when the constructor was never run.
            synthetic = getattr(self, "_synthetic", None)
            if synthetic is not None:
                synthetic.close()


def _open_unar_blob_pipe(
    path: Path,
    program: str | None = None,
    usage: ResourceUsageRecorder | None = None,
) -> tuple[subprocess.Popen[bytes], BinaryIO]:
    """``unar`` for the one-entry archive :func:`decompress_rar3_blob` builds."""
    return open_unar_stdout(
        path, [0], purpose=UNAR_PURPOSE, program=program, usage=usage
    )


# A member with no owner record: all four owner fields ``None``.
_NO_OWNER = RarOwner(None, None, None, None)


class RarReader(BaseArchiveReader):
    """Reads RAR archives: native metadata parse + RARLAB ``unrar`` for data."""

    # The header walk (listing_cost REQUIRES_SCANNING) runs inside open_archive, so the
    # table exists before members() and the report peek can return it.
    _MEMBER_LIST_UPFRONT = True
    _LINK_TARGETS_IN_DATA = True

    def __init__(
        self,
        source: ArchiveSource,
        streaming: bool,
        passwords: _PasswordCandidates | None,
        encoding: str | None,
        archive_name: str | None,
        config: ArchiveyConfig,
        collector: DiagnosticCollector | None = None,
        member_streams: MemberStreams = MemberStreams(0),
        open_site: OpenSite | None = None,
        *,
        volume_count: int = 1,
        start_offset: int = 0,
        end_offset: int | None = None,
        program_resources: ProgramResources | None = None,
    ) -> None:
        """Open the source, parse every header, and build the member table.

        The steps, in order: set up per-reader state; refuse a non-seekable source;
        find the volumes and where the RAR starts and ends in the source
        (:meth:`RarSpool.open_shared`); note what the source's shape will cost to copy
        (:meth:`_source_copy_notes`); parse the headers, trying the passwords
        (:meth:`_parse_archive`); decide how ``unrar`` will reach the volumes
        (:meth:`RarSpool.choose_unrar_paths`); work out what is encrypted and what a
        solid decode reaches only through encrypted data; revise the copy notes for
        the data program (:meth:`_program_copy_notes`); check the listing's metadata
        budget (:meth:`_check_header_metadata_budget`, which can refuse the archive);
        decode compressed comments; build the members and link RAR5 file copies to
        their sources (:meth:`_resolve_file_copies`); note a member no direct read
        serves under ``RarDecompressor.NONE``; price each member's dictionary memory;
        and report damaged service headers
        (:func:`.diagnostics.emit_service_header_diagnostics`, which a strict policy
        turns into a refusal). No member data is decoded here; the one decode at open is
        a compressed RAR 1.5-4 comment (:meth:`_resolve_rar3_comment`).
        """
        super().__init__(
            ArchiveFormat.RAR,
            streaming,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
        )
        # Applied to RAR 1.5-4 names stored as 8-bit bytes; RAR5 names are UTF-8.
        self._names = NameFallback(encoding)
        self._source = source
        # The call's ``FormatPolicy._libraries_off``: ``cryptography`` there reads
        # as not installed for this reader.
        self._excluded = self._config.formats._libraries_off
        kdf_budget = KeyDerivationBudget(self._config.decoder_limits)
        self._usage.watch_key_derivation(kdf_budget)
        # The candidates, the key-derivation cache, and what trying them settled.
        self._passwords = RarPasswords(
            passwords or _PasswordCandidates(), kdf_budget, self._archive_name
        )
        self._watch_provider_of(passwords)
        # The members a mask on the original selects alone (_plain_unrar_masks).
        self._plain_masks: dict[int, str] | None = None
        # Whether reads may be fed rolling volumes (:meth:`_rolling_ok`).
        self._rolling_volumes: bool | None = None
        self._volume_count = max(source.volume_count, volume_count)
        self._member_positions: dict[int, int] | None = None
        # The data program, with ``AUTO`` resolved once for the life of this reader.
        # ``RarOptions.unrar_path`` / ``unar_path``: the one binary each program
        # may be, or ``None`` to search ``PATH``. Every spawn passes them on.
        self._unrar_program = _program_path(
            format_options_of(self._config, RarOptions).unrar_path
        )
        self._unar_program = _program_path(
            format_options_of(self._config, RarOptions).unar_path
        )
        self._decompressor = _resolve_decompressor(
            format_options_of(self._config, RarOptions).decompressor,
            self._unrar_program,
            self._unar_program,
        )
        # The volume set, the files ``unrar`` and ``unar`` read, and the one spool
        # budget every copy of this reader is charged to. Its lock also guards the
        # synthetic-archive state above.
        self._spool = RarSpool(
            source=source,
            config=self._config,
            archive_name=self._archive_name,
            decompressor=self._decompressor,
            usage=self._usage,
        )
        # The synthetic archives kept for ``unrar`` reads, charged to the spool and
        # under its lock.
        self._synthetics = RarSyntheticFiles(self._spool, self._translated_errors)
        # The nonsolid pass's batches while it runs: each batched member's slot, and
        # the opener that serves it from its batch's run (``_pass_member_stream``).
        # One pass runs at a time per reader (a second operation is refused while one
        # is active), so one field serves.
        self._pass_batched: (
            tuple[
                dict[int, tuple[_NonsolidBatch, int, int, _DictionaryCost]],
                Callable[[ArchiveMember], MemberStreamParts],
            ]
            | None
        ) = None
        self._open_archive(
            source,
            start_offset=start_offset,
            end_offset=end_offset,
            program_resources=program_resources,
        )

    def _open_archive(
        self,
        source: ArchiveSource,
        *,
        start_offset: int,
        end_offset: int | None,
        program_resources: ProgramResources | None,
    ) -> None:
        """The open steps after the per-reader state: the parse and the member table
        (:meth:`__init__` lists them). The forward reader replaces them
        (``rar.forward_reader``)."""
        archive_name = self._archive_name
        if not source.seekable():
            # ``RarReadBackend.open_read`` routes such a source to the forward reader.
            raise StreamNotSeekableError(
                "RarReader reads a seekable source; a non-seekable one is read by "
                "RarForwardReader.",
                archive_name=archive_name,
                source_format=ArchiveFormat.RAR,
            )

        # Where the RAR proper starts inside ``source``: detection's payload_offset
        # for a self-extracting file, 0 otherwise. The parser scan skips invalid
        # decoys the same way detection does (then falls back to the first
        # identified candidate if none validate), but pinning volume 1 to that
        # origin still avoids a second scan, and still matters for a CRC-valid
        # decoy that would win as first-VALID. A discovered multi-volume set moves
        # it to ``RarSpool.volume0_parse_origin`` and reads from 0
        # (:meth:`RarSpool.open_shared`).
        self._shared, count = self._spool.open_shared(
            self._seek_handle_wrapper(), start_offset
        )
        if count is not None:
            self._volume_count = count
        self._origin = self._spool.origin
        # Where a lone archive's region ends: a signed executable's certificate table
        # follows it, read from the executable's headers by detection or, under a
        # forced ``format=``, by ``open_archive`` (``ReadBackend.open_read``). The
        # header walk reads a view that stops there, so its trailing-data check never
        # reaches the table and its SFX scan never takes a signature inside it.
        # ``unrar`` reads the real file: the end bounds archivey's own checks only. A
        # volume set is left as it is: its parts are joined, and no part's table ends
        # the join.
        self._end: int | None = end_offset if self._spool.set_size() <= 1 else None
        self._cost_notes = self._source_copy_notes(source)
        self._archive, self._unrar_password = self._parse_archive()
        self._spool.old_numbering = self._archive.old_volume_naming
        if self._salvage_mode.enabled and self._archive.has_header_encryption:
            if self._salvage_mode.searched_bytes or any(
                info.found is not None for info in self._archive.members
            ):
                # A set whose plain volumes salvage already searched: only the
                # volumes with encrypted headers are read without it.
                emit_rar_salvage_unavailable(
                    self._diagnostics_collector,
                    self._archive_name,
                    self._salvage_mode,
                    "some of its volumes have encrypted headers, and archivey has no "
                    "header search for encrypted RAR headers, so those volumes are "
                    "read as they are without salvage; the volumes with plain "
                    "headers are salvaged",
                    whole=False,
                )
            else:
                emit_rar_salvage_unavailable(
                    self._diagnostics_collector,
                    self._archive_name,
                    self._salvage_mode,
                    "its headers are encrypted, and archivey has no header search "
                    "for encrypted RAR headers, so the archive is read as it is "
                    "without salvage",
                )
        # A lone archive stored as a resource of the PE program it sits in: the rest
        # of the program after that resource is not data after the archive, but bytes
        # after the program are (``_skip_program_tail``). Decided here, while nothing
        # else reads the source, and only when the walk found such bytes.
        self._skip_program_tail(program_resources)
        self._spool.choose_unrar_paths(is_volume=self._archive.is_volume)
        # unrar only consults the password when something is actually encrypted, so
        # a spawn for a plain archive is not given one: nothing is decrypted with it,
        # and handing a secret to a subprocess that ignores it buys nothing.
        # ``ArchiveInfo.is_encrypted`` is narrower: encrypted headers only.
        #
        # ``info.known_encrypted`` here is the definite answer, not the fail-closed one
        # the member is presented with: a member whose header was cut short says
        # nothing about the archive around it. Reading the presented flag instead
        # would let one damaged member of a wholly plaintext archive hand the caller's
        # password to every ``unrar`` spawn, and relabel an ordinary empty read as a
        # wrong password.
        self._archive_has_encryption = self._archive.has_header_encryption or any(
            info.known_encrypted for info in self._archive.members
        )
        if self._archive.has_header_encryption:
            # The headers were decrypted to list the archive (``rar.rar3`` /
            # ``rar.rar5``).
            note_crypto_use(self._usage)
        self._behind_encryption = self._members_behind_encryption()
        if self._in_set:
            self._volume_count = max(self._volume_count, self._spool.set_size() or 1)
        # Each compressed member's solid run under unar (``_unar_solid_runs``).
        self._unar_runs: dict[int, SolidRun] | None = None
        # ``_member_for`` and ``_measured_size``: a pass over members of unknown size.
        self._members_by_raw: dict[int, ArchiveMember] | None = None
        self._unmeasurable: set[int] = set()
        # Built once from the parse, and only when the caller chose unar: it holds the
        # refusals and the pipe layout, and none of it applies to unrar.
        self._unar_policy: UnarRarPolicy | None = (
            UnarRarPolicy(self._archive)
            if self._decompressor is RarDecompressor.UNAR
            else None
        )
        self._cost_notes = self._program_copy_notes(source, self._cost_notes)
        # Members an unknown-version member ahead of them keeps from being decoded:
        # by any program in its solid stream, by ``unrar`` in the rest of a solid
        # archive. Keyed by ``id`` of the parsed member.
        self._solid_after_undecodable = solid_after_undecodable(self._archive)
        self._check_header_metadata_budget()
        self._archive.comment = self._resolve_rar3_comment(self._archive.comment)
        for info in self._archive.members:
            info.comment = self._resolve_rar3_comment(info.comment)
        self._members = [
            self._to_member(info, index)
            for index, info in enumerate(self._archive.members)
        ]
        self._resolve_file_copies()
        if (
            self._decompressor is RarDecompressor.NONE
            and self._some_member_needs_a_program()
        ):
            self._cost_notes = (*self._cost_notes, _NO_DECOMPRESSOR_NOTE)
        # The dictionary memory each member's read costs under the program that will
        # run it, keyed by ``id(member)``, checked against
        # ``DecoderLimits.max_decoder_memory`` before that program starts. The two
        # programs allocate differently, so each has a rule. Under ``NONE`` nothing runs
        # and nothing consults this.
        self._dictionary_costs = self._dictionary_cost_map()
        # SERVICE headers (``CMT``, ``QO``) are not members, so the walk above never
        # reaches them, and a damaged one would otherwise report nothing under any
        # policy.
        emit_service_header_diagnostics(
            self._diagnostics_collector, self._archive_name, self._archive
        )

    def _source_copy_notes(self, source: ArchiveSource) -> tuple[str, ...]:
        """The open-time cost notes the source's shape calls for.

        They come from the source shape, not from later materialization
        (CostReceipt is a static snapshot; see topics/access-modes.md). With no
        program nothing is ever copied, so there is no copy to warn about.
        """
        notes = (
            ()
            if self._decompressor is RarDecompressor.NONE
            else _rar_stream_copy_cost_notes(
                source,
                self._config.spool_limits,
                self._spool.copy_size(),
                self._decompressor_name(),
            )
        )
        if (
            format_options_of(self._config, RarOptions).decompressor
            is RarDecompressor.AUTO
            and self._decompressor is RarDecompressor.UNAR
        ):
            notes = (AUTO_CHOSE_UNAR_NOTE, *notes)
        return notes

    def _program_copy_notes(
        self, source: ArchiveSource, notes: tuple[str, ...]
    ) -> tuple[str, ...]:
        """Revise ``notes`` once the listing says what the data program will copy."""
        if self._unar_policy is None and self._decompressor is not RarDecompressor.NONE:
            # Reads through unrar copy one member, or one solid stream, not the
            # archive.
            notes = _rar_member_copy_notes(
                source,
                self._config.spool_limits,
                solid=self._archive.is_solid,
                rolling=self._rolling_ok(),
            )
        if (
            self._unar_policy is not None
            and source.path is not None
            and self._spool.set_size() <= 1
            and self._origin + self._archive.sfx_offset > 0
        ):
            # ``_unar_archive_path`` copies a prefixed file from where the RAR starts,
            # within the spool limit; the size is known, so the note can say whether
            # the copy will be refused.
            notes = (
                *notes,
                *_bounded_copy_notes(
                    _single_disk_copy_note("unar"),
                    "the archive",
                    "a prefixed archive for unar",
                    self._config.spool_limits,
                    self._spool.unar_copy_size(self._archive.sfx_offset),
                    "unar",
                ),
            )
        return notes

    def _members_behind_encryption(self) -> set[int]:
        """Members a solid decode reaches only through an encrypted one, by ``id``.

        That is everything after the first member that is encrypted, or possibly
        encrypted, up to the next member that restarts the decoder
        (:func:`_restarts_decoder`), which starts a new solid group. Empty for a
        non-solid archive. Read by ``_member_needs_password``.
        """
        behind: set[int] = set()
        if self._archive.is_solid:
            seen_encrypted = False
            for info in self._archive.members:
                if _restarts_decoder(info):
                    seen_encrypted = False
                if seen_encrypted:
                    behind.add(id(info))
                seen_encrypted = (
                    seen_encrypted or info.is_encrypted or info.encryption_unknown
                )
        return behind

    def _some_member_needs_a_program(self) -> bool:
        """Whether some file's data cannot be read without ``unrar`` or ``unar``."""
        # Not ``not _can_direct_read``: a member whose header stopped before its
        # encryption record can still be served by ``_confirm_unsettled_plaintext``,
        # and a file copy's refusal comes from its source, which is in this walk too.
        return any(
            member.is_file
            and not info.is_file_copy()
            and (
                not self._is_directly_sliceable(info)
                or (
                    info.is_encrypted
                    and not (self._natively_decryptable(info) and self._crypto_usable())
                )
            )
            for member, info in zip(self._members, self._archive.members, strict=True)
        )

    def _dictionary_cost_map(self) -> dict[int, _DictionaryCost]:
        """Each member's dictionary cost under the chosen program, by ``id(member)``."""
        if self._unar_policy is not None:
            return self._unar_dictionary_cost_map()
        return {
            id(member): cost
            for member, cost in zip(
                self._members, _unrar_dictionary_costs(self._archive), strict=True
            )
        }

    def _missing_data_error(
        self, member: ArchiveMember, info: RarMemberInfo
    ) -> TruncatedError | None:
        """Why this member's data cannot be read for a missing volume, or a volume
        cut inside it (``packed_cut``), or ``None``.

        Decided from the listing, before any decompressor runs. A member that runs
        into a missing volume, or starts in one, has part of its data missing
        (``split_after`` / ``split_before`` left on after the merge). In a solid
        archive a member past a gap needs the solid stream that ran through the
        missing volume; ``unrar`` reports checksum errors for those.
        """
        if info.packed_cut:
            detail = (
                "is cut short: its packed data runs past the end of its volume, "
                "where the next volume's bytes start"
            )
        elif info.split_after:
            detail = "continues into a volume that is missing from the set"
        elif info.split_before:
            detail = "starts in a volume that is missing from the set"
        elif (
            self._archive.is_solid
            and (start := self._spool.segment_start(info.volume_index)) is not None
            and start > 1
        ):
            detail = (
                "is in a solid archive past a missing volume, and its data depends "
                "on the solid stream that ran through it"
            )
        else:
            return None
        return TruncatedError(
            f"RAR member {quoted(member.name)} {detail}.",
            archive_name=self._archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )

    def _encryption_damaged_error(self, member: ArchiveMember) -> CorruptionError:
        """The refusal of a member whose encryption record cannot be read: nobody has
        the salt and IV its data is encrypted under."""
        return CorruptionError(
            f"RAR member {quoted(member.name)} cannot be decrypted: the encryption "
            "record in its header is damaged.",
            archive_name=self._archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )

    def _cut_data_error(
        self, member: ArchiveMember, info: RarMemberInfo
    ) -> TruncatedError | None:
        """Why a program cannot read this member: the file ends inside its packed data.

        Decided from the listing, as :meth:`_missing_data_error` is. The callers ask
        only for a member a program would decode, and that set differs between them.
        :meth:`_open_member` asks after it has sliced a stored plaintext member and
        decrypted a stored encrypted one itself; both read up to the cut and then
        raise. The solid pass asks for every member it does not slice directly, so
        there a stored encrypted member is refused before any byte. ``unrar`` cannot
        say why it failed on such a member. It exits 3, which for an encrypted member
        that wrote nothing is also its RAR4 answer to a wrong password, and the bytes
        it writes for the gap can fail the digest as corruption before its exit code
        is read. ``None`` when the source size is not known.
        """
        size = self._shared.size
        if size is None:
            return None
        if info.data_parts:
            offset, part_size = info.data_parts[-1]
            end = offset + part_size
        elif _data_is_in_one_place(info):
            end = info.data_offset + info.compress_size
        else:
            return None
        if end <= size:
            return None
        if self._spool.set_size() > 1:
            # Offsets in a volume set are in the volumes laid end to end, which
            # locate nothing in any one file.
            where = "its packed data runs past the end of the set's volumes"
        else:
            where = (
                f"its packed data ends at byte {end}, past the end of the file "
                f"({size} bytes)"
            )
        return TruncatedError(
            f"RAR member {quoted(member.name)} is cut short: {where}.",
            archive_name=self._archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )

    def _decompressor_name(self) -> str:
        """The data program as the open-time notes name it."""
        if self._decompressor is RarDecompressor.UNAR:
            return "unar"
        return "RARLAB unrar or rar"

    def _parse_archive(self) -> tuple[RarArchive, str | None]:
        """Parse the headers, trying the password candidates when they are encrypted.

        Returns the listing and the password to hand ``unrar`` (see the comment at
        the return). For a lone ``OpenFile``, which is never searched for the other
        volumes, a missing volume's message ends with the remedy: pass the parts as
        a list (``REMOTE_VOLUMES_AS_LIST``).
        """
        remedy = (
            REMOTE_VOLUMES_AS_LIST
            if self._source is not None and self._source.is_lone_remote
            else None
        )
        salvage = self._salvage_mode
        if salvage.enabled:
            # Each parse searches from the start again (``_parse_headers``): only
            # the records of the parse that stands are made, once.
            salvage.hold()
        try:
            try:
                archive = self._parse_headers(None)
            except EncryptionError:
                if not self._passwords.candidates.has_passwords():
                    raise
                archive = self._passwords.candidates.attempt(None, self._parse_headers)
            # A set whose last volume present says another follows: list what the
            # volumes hold, then raise (``_iter_members``), as for a cut file.
            mark_missing_next_volume(
                archive,
                volumes_read=(
                    self._spool.numbers[-1]
                    if self._spool.numbers
                    else max(self._spool.set_size(), 1)
                ),
                remedy=remedy,
            )
            # first_candidate_str is the first configured candidate when
            # headers parsed without a password (data-only encryption; a wrong
            # guess is rejected by PswCheck or unrar exit 11). After
            # attempt(), record_success has moved the working password to
            # the front of _known_good, so the same call is the password that
            # worked. core.py mints a fresh _PasswordCandidates per
            # open_archive, so _known_good is not shared across archives.
            return archive, self._passwords.first_candidate_str()
        except _PasswordCandidatesExhausted as exc:
            message = (
                exc.last_error.message
                if exc.last_error is not None
                else "Password required to decrypt RAR headers"
            )
            raise EncryptionError(message) from exc
        except UnsupportedFeatureError as exc:
            if remedy is None or exc.raw_message != NEED_FIRST_VOLUME_MSG:
                raise
            raise UnsupportedFeatureError(
                f"{NEED_FIRST_VOLUME_MSG}. {remedy}",
                source_format=exc.source_format,
                archive_name=exc.archive_name,
            ) from exc
        finally:
            if salvage.enabled:
                salvage.release()

    def _parse_headers(self, password: bytes | None) -> RarArchive:
        """Run the header parser over the source, in the shape the source has.

        A set of volume files, a set of stream volumes, one file, and one stream
        each need their own handles; the parse itself is the same. In salvage mode
        each parse (a retry with a password too) searches from the start again.
        """
        salvage = self._salvage_mode
        if salvage.enabled:
            salvage.restart()
        archive = self._parse_headers_in_shape(password)
        if salvage.enabled:
            salvage.finish()
        return archive

    def _parse_headers_in_shape(self, password: bytes | None) -> RarArchive:
        if len(self._spool.paths) > 1:
            return self._parse_volume_files(password)
        if len(self._spool.stream_items) > 1:
            return self._parse_stream_volumes(password)
        # Single volume: a path source, or a lone stream. Nothing is copied here: a
        # stream volume *set* is parsed from views over the originals (above), and
        # any copy waits for a member read.
        if self._spool.paths:
            return self._parse_lone_file(password)
        return self._parse_lone_stream(password)

    def _parse_volume_files(self, password: bytes | None) -> RarArchive:
        """Parse a set of volume files, each opened on its own."""
        handles: list[BinaryIO] = []
        try:
            for index, path in enumerate(self._spool.paths):
                handle = path.open("rb")
                if index == 0 and self._spool.volume0_parse_origin:
                    handle.seek(self._spool.volume0_parse_origin)
                handles.append(handle)
            return parse_rar_volumes(
                handles,
                password=password,
                max_members=self._config.listing_limits.max_members,
                max_metadata_bytes=self._config.listing_limits.max_metadata_bytes,
                kdf_cache=self._passwords.kdf_cache,
                excluded=self._excluded,
                salvage=self._salvage_mode,
                name_fallback=self._names,
                volume_numbers=self._spool.numbers,
            )
        finally:
            for handle in handles:
                handle.close()

    def _parse_stream_volumes(self, password: bytes | None) -> RarArchive:
        """Parse a set of stream volumes, not yet copied anywhere."""
        # The header walk needs each volume as its own stream positioned at its
        # start, which the concatenation cannot be, so mint one bounded view per
        # volume over the same source. Views are non-owning and take the shared
        # lock, so nothing here touches the caller's streams.
        views: list[BinaryIO] = []
        try:
            for index, (start, size) in enumerate(self._spool.stream_volume_ranges()):
                view = self._shared.view(start, size)
                views.append(view)
                if index == 0 and self._spool.volume0_parse_origin:
                    view.seek(self._spool.volume0_parse_origin)
            return parse_rar_volumes(
                views,
                password=password,
                max_members=self._config.listing_limits.max_members,
                max_metadata_bytes=self._config.listing_limits.max_metadata_bytes,
                kdf_cache=self._passwords.kdf_cache,
                excluded=self._excluded,
                salvage=self._salvage_mode,
                name_fallback=self._names,
            )
        finally:
            for view in views:
                view.close()

    def _parse_lone_file(self, password: bytes | None) -> RarArchive:
        """Parse one archive file; a later volume alone is read as an incomplete set."""
        max_members = self._config.listing_limits.max_members
        max_metadata_bytes = self._config.listing_limits.max_metadata_bytes
        with self._spool.paths[0].open("rb") as file:
            handle: BinaryIO = (
                file
                if self._end is None
                else SlicingStream(file, start=0, length=self._end)
            )
            handle.seek(self._origin)
            salvage = self._salvage_mode
            try:
                archive = parse_rar_archive(
                    handle,
                    password=password,
                    max_members=max_members,
                    max_metadata_bytes=max_metadata_bytes,
                    kdf_cache=self._passwords.kdf_cache,
                    excluded=self._excluded,
                    salvage=salvage,
                    name_fallback=self._names,
                )
            except UnsupportedFeatureError:
                # "Need first volume": a later volume alone. Its name says
                # which one, so it is read as a set missing the others.
                if self._spool.lone_number is None:
                    raise
                self._spool.numbers = [self._spool.lone_number]
                handle.seek(self._origin)
                if salvage.enabled:
                    # Drops what the first walk made, held back (``_parse_archive``):
                    # the walk below records the same ranges, in volume
                    # ``RarSpool.lone_number``.
                    salvage.restart()
                return parse_rar_volumes(
                    [handle],
                    password=password,
                    max_members=max_members,
                    max_metadata_bytes=max_metadata_bytes,
                    kdf_cache=self._passwords.kdf_cache,
                    excluded=self._excluded,
                    salvage=self._salvage_mode,
                    name_fallback=self._names,
                    volume_numbers=self._spool.numbers,
                )
            return archive

    def _parse_lone_stream(self, password: bytes | None) -> RarArchive:
        """Parse one archive stream; a lone later volume is refused as incomplete."""
        view = self._shared.view(0, self._end)
        try:
            view.seek(self._origin)
            archive = parse_rar_archive(
                view,
                password=password,
                max_members=self._config.listing_limits.max_members,
                max_metadata_bytes=self._config.listing_limits.max_metadata_bytes,
                kdf_cache=self._passwords.kdf_cache,
                excluded=self._excluded,
                salvage=self._salvage_mode,
                name_fallback=self._names,
            )
            if archive.is_volume and not archive.needs_next_volume:
                if archive.main_lost:
                    # Salvage read on without MAIN: the volume flag is inferred
                    # from the members' split flags, and the listing ends in the
                    # default's error, as from a file (``_parse_lone_file``).
                    return archive
                # A lone volume that says nothing follows it is a later
                # volume, or the only one, of a set. One that says another
                # follows is volume 1 here: the parse refuses a later volume
                # from its volume number (RAR5 MAIN, RAR 3.0+ end block) or a
                # first member that continues an earlier one. Only a RAR 1.5 /
                # 2.x later volume whose first member starts on its boundary
                # records neither, and lists as volume 1 of an incomplete set.
                message = "Incomplete RAR multi-volume set: additional volumes required"
                if self._source is not None and self._source.is_lone_remote:
                    # A lone OpenFile is never searched for the other volumes.
                    message += f". {REMOTE_VOLUMES_AS_LIST}"
                raise TruncatedError(message)
            return archive
        finally:
            view.close()

    def _unrar_data_password(self) -> str | None:
        """The password to hand an ``unrar`` spawn, or ``None`` when none is needed.

        ``RarPasswords.first_candidate_str`` returns a configured candidate whenever the
        caller supplied one, encrypted archive or not. Passing that on made every
        ``unrar`` spawn carry a password the archive has no use for — which is how a
        password that cannot be handed to ``unrar`` at all (see
        :func:`rar.unrar._password_stdin_bytes`) stopped a plain archive from opening.

        The gate is the whole archive rather than the member being read, and
        deliberately so: on a solid archive a plain member's block can sit behind an
        encrypted one, so ``unrar`` may need the password to reach a member that is
        not itself encrypted. An archive with nothing encrypted anywhere needs it on
        no path at all, which is the case worth cutting.
        """
        return self._unrar_password if self._archive_has_encryption else None

    def _member_needs_password(self, raw: RarMemberInfo) -> bool:
        """Whether a spawn reading only this member has any use for a password.

        It does when the headers are encrypted (the program cannot list without it),
        when the member is encrypted or its encryption is unknown, and in a solid
        archive when an encrypted member comes before it: the decode runs through
        that member's data first. Otherwise no password is handed over, so the
        caller's password reaches ``unrar`` or ``unar`` only for a read that uses it.
        """
        return (
            self._archive.has_header_encryption
            or raw.is_encrypted
            or raw.encryption_unknown
            or id(raw) in self._behind_encryption
        )

    def _member_data_password(self, member: ArchiveMember) -> str | None:
        """The password to hand the ``unrar`` or ``unar`` spawn that reads ``member``.

        ``None`` for a member that needs none (:meth:`_member_needs_password`).
        ``unrar`` takes one password and cannot try a list, so a candidate list is
        resolved here. A RAR5 member carries a PswCheck, so its password is picked
        per member, before ``unrar`` runs. A plain member of a solid archive behind
        an encrypted one needs that member's password. An encrypted member without a
        usable check (RAR3/4) is judged by decoding it
        (:meth:`_unchecked_data_password`).

        Raises :class:`EncryptionError` when the member's data is encrypted, or is
        packed data behind encrypted data in its solid group, and no password is
        available, before any program is started.
        """
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        if not self._member_needs_password(raw):
            return None
        enc = raw.file_encryption
        if enc is not None and _psw_check_usable(enc):
            return self._passwords.checked_data_password(enc, member)
        if self._archive.is_solid:
            password = self._archive_data_password()
        elif raw.is_encrypted:
            password = self._unchecked_data_password(member)
        else:
            password = self._unrar_data_password()
        if password is None and (
            raw.is_encrypted
            or (id(raw) in self._behind_encryption and has_packed_data(raw))
        ):
            # ``unrar -p-`` decodes a RAR 1.5-4 member's ciphertext as if it were
            # plain and can write bytes before it fails. The header says the data is
            # encrypted, so with no password the read is refused before it starts,
            # as a stored member's is (``_stored_data_password``). A plain member
            # behind an encrypted one with nothing packed needs no decode, and the
            # caller serves it with no program.
            raise EncryptionError(
                "Password required to read this encrypted member",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        return password

    def _archive_data_password(self) -> str | None:
        """The password for an ``unrar`` spawn that decodes the whole archive.

        Taken from the first member whose PswCheck can judge a candidate; the pass
        spawn and a solid archive's plain members read through it. With no such
        member (RAR3/4), a candidate list is judged on one encrypted member: in a
        solid archive the first, which the solid stream decodes first anyway; in a
        non-solid one the smallest, the cheapest to decode.
        """
        if self._passwords.candidates.has_passwords():
            member = self._archive_check_member
            if member is not None:
                raw = member._raw
                assert isinstance(raw, RarMemberInfo)
                assert raw.file_encryption is not None
                return self._passwords.checked_data_password(
                    raw.file_encryption, member
                )
            reference = self._unchecked_reference_member()
            if reference is not None:
                return self._unchecked_data_password(reference, for_archive=True)
        return self._unrar_data_password()

    @functools.cached_property
    def _archive_check_member(self) -> ArchiveMember | None:
        """The first member whose PswCheck can judge a candidate, found on first use."""
        return next(
            (
                candidate
                for candidate in self._members
                if isinstance(candidate._raw, RarMemberInfo)
                and candidate._raw.file_encryption is not None
                and _psw_check_usable(candidate._raw.file_encryption)
            ),
            None,
        )

    def _unchecked_reference_member(self) -> ArchiveMember | None:
        """The encrypted member a RAR3/4 candidate list is judged on for the archive."""
        return self._unchecked_reference

    @functools.cached_property
    def _unchecked_reference(self) -> ArchiveMember | None:
        """:meth:`_unchecked_reference_member`, found on first use."""
        encrypted = [
            member
            for member in self._members
            if isinstance(member._raw, RarMemberInfo)
            and member._raw.is_encrypted
            and member._raw.is_payload_file()
            and member.is_file
            # A member of unknown size gets only a prefix probe and no full check
            # (``_probe_unknown_size``), so a sized member judges candidates better.
            and member.size is not None
            and member.size > 0
            # A member whose data is cut or in a missing volume fails to decode
            # with every candidate, so it cannot judge them.
            and self._cut_data_error(member, member._raw) is None
            and self._missing_data_error(member, member._raw) is None
            and not member._raw.encryption_damaged
            # Nor can a found member that nothing confirms, whose data can be
            # anything, or one whose solid stream runs through lost bytes.
            and not (member._raw.found is not None and not member._raw.found.confirmed)
            and self._lost_chain_error(member, member._raw) is None
        ]
        if not encrypted:
            return None
        if self._archive.is_solid:
            return encrypted[0]
        return min(encrypted, key=_member_stream_size)

    def _unchecked_data_password(
        self, reference: ArchiveMember, *, for_archive: bool = False
    ) -> str | None:
        """The candidate that decodes ``reference``, an encrypted member with no check.

        RAR3/4 records no password check value, so a candidate is judged by decoding
        (:func:`~archivey.internal.password_confirm.attempt_with_confirm`): a bounded
        probe of the first :data:`PASSWORD_CONFIRM_PREFIX_BYTES` of output, which the
        decoder fails for about two wrong keys in three (one in two when solid), and
        when several candidates survive it, a full decode checked against the
        member's CRC. A stored member has no decoder to object, so its check is the
        digest over a native decryption (:meth:`_stored_check`).

        Only a list is judged this way. One password goes to ``unrar`` unjudged, as
        before: the CRC at the member's end is its check. So does the header
        password of an ``-hp`` archive, which decrypting the headers already proved.

        ``for_archive`` says ``reference`` only stands in for the archive (the solid
        pass reads every member through one spawn). If ``reference`` itself cannot be
        decoded on its own (``unrar`` cannot be handed its name), the list is then not
        judged, as before, rather than refusing a read that does not need it.
        """
        if (
            not self._passwords.candidates.has_passwords()
            or not self._passwords.candidates.is_ambiguous()
            or self._archive.has_header_encryption
        ):
            return self._unrar_data_password()
        found = self._passwords.judged(
            reference,
            lambda: self._unchecked_password_checks(reference),
            for_archive=for_archive,
        )
        if found is None:
            return self._unrar_data_password()
        return _password_as_str(found)

    def _unchecked_password_checks(
        self, member: ArchiveMember
    ) -> tuple[PasswordCheck, PasswordCheck | None, Callable[[], None]]:
        """The bounded probe and the full check for one encrypted RAR3/4 member,
        and the cleanup to run once the candidate is chosen (or none was).

        The cleanup removes the synthetic archive the probes read, so a probed
        member is not left on disk, charged to the spool limit, while its read
        copies it again.
        """
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        if self._stored_natively_checkable(raw):
            return (
                (lambda password: self._stored_check(raw, password)),
                None,
                _no_cleanup,
            )

        size = member.size
        crc = raw.crc32 if not _crc_is_tweaked(raw) else None
        # Unlike the read path, a tweaked digest does not count here: it can only be
        # verified once a password is chosen, so for such a member the program's exit
        # code is the only CRC signal the probe gets, and suppressing it would leave
        # none.
        has_hash = bool(member.hashes)
        cleanup = _no_cleanup
        if self._unar_policy is not None:
            unar_spawn = self._unar_spawner(member, raw, self._unar_policy)

            def spawn(password: str | None) -> BinaryIO:
                return unar_spawn(password, has_hash)

        else:
            unrar_spawn, cleanup = self._unrar_spawner(member, raw)

            def spawn(password: str | None) -> BinaryIO:
                return unrar_spawn(password, has_hash)

        def decode_check(
            password: bytes, plan: PasswordConfirmPlan | None
        ) -> tuple[bytes, PasswordConfirmVerdict]:
            stream = spawn(_password_as_str(password))
            try:
                verdict = (
                    _probe_unknown_size(stream, crc)
                    if plan is None
                    else run_password_confirm_plan(stream, plan)
                )
            except (
                UnsupportedFeatureError,
                PackageNotInstalledError,
                ResourceLimitError,
            ):
                raise
            except EncryptionError as exc:
                # The program itself said the password is wrong.
                raise wrong_password_error(
                    "Wrong password for this RAR member"
                ) from exc
            except ArchiveyError as exc:
                # The decoder objected, the output ended early, or a CRC mismatched.
                # A wrong key does that, and so does damage the right key decodes
                # into; the attempt still moves on, but its message must not claim
                # which one it was.
                raise _undecodable_with_candidate() from exc
            finally:
                # Stops the program when the plan ended before its output did; only
                # what was read above is judged.
                stream.close()
            if verdict is PasswordConfirmVerdict.REJECTED:
                raise _undecodable_with_candidate()
            return password, verdict

        if size is None:
            # No length to plan a prefix against: a short read would reject the
            # right key. The probe stays bounded and has no full check.
            return (lambda password: decode_check(password, None), None, cleanup)
        bounded = plan_password_confirm(
            [(size, crc)],
            None,
            budget=PASSWORD_CONFIRM_PREFIX_BYTES,
            # A wrong RAR3/4 key fails the decoder within the prefix for only about
            # two in three candidates (dev-docs/formats/rar.md §2.2), so surviving it
            # is evidence, never proof; the stored case is handled natively above.
            codec_rejects=not raw.is_stored,
        )
        full: PasswordConfirmPlan | None = None
        if not bounded.confirms and crc is not None:
            full = plan_password_confirm(
                [(size, crc)],
                None,
                budget=PASSWORD_CONFIRM_PREFIX_BYTES,
                codec_rejects=False,
            )
            if full == bounded or not full.confirms:
                full = None
        full_plan = full
        return (
            lambda password: decode_check(password, bounded),
            None
            if full_plan is None
            else (lambda password: decode_check(password, full_plan)),
            cleanup,
        )

    def _crypto_usable(self) -> bool:
        """Whether ``cryptography`` can decrypt here: installed, and not turned off by
        the call's ``FormatPolicy._libraries_off``."""
        return CRYPTO_PACKAGE not in self._excluded and _crypto_available()

    def _natively_decryptable(self, raw: RarMemberInfo) -> bool:
        """Whether this is a stored, encrypted member archivey can decrypt itself.

        A stored member's packed bytes are its content once decrypted, so no decoder is
        needed. RAR 2.9 to 4 encrypt them with AES-128-CBC under a key and IV the
        password and the member's 8-byte salt give; RAR5 with AES-256-CBC under a key
        from the password and the member's salt, and the IV in its encryption record.
        Either way the ciphertext is the plaintext padded to whole 16-byte blocks, so
        the two sizes must agree with that. A member whose header leaves the size
        unknown does not qualify (:func:`_size_left_unknown`): the padding hides
        where its plaintext ends, and ``unrar`` reads it. Only a member in one part
        qualifies: each part of a split member has its own encryption record.
        Whether ``cryptography`` is installed is not part of this answer
        (:meth:`_decrypts_natively`).
        """
        if not (
            raw.is_encrypted
            and raw.is_stored
            and not raw.encryption_unknown
            and not raw.size_unknown
            and not raw.data_parts
            and _data_is_in_one_place(raw)
            and raw.compress_size % AES_BLOCK_SIZE == 0
            and raw.file_size <= raw.compress_size < raw.file_size + AES_BLOCK_SIZE
        ):
            return False
        if self._archive.version == 5:
            enc = raw.file_encryption
            return (
                enc is not None
                and enc.algo == _RAR5_XENC_AES256
                and enc.iv is not None
                and len(enc.iv) == AES_BLOCK_SIZE
            )
        return (
            raw.rar3_salt is not None
            and raw.extract_version is not None
            and raw.extract_version >= RAR3_AES_EXTRACT_VERSION
        )

    def _decrypts_natively(self, raw: RarMemberInfo) -> bool:
        """Whether a read of ``raw`` decrypts it here instead of running a program.

        Without ``cryptography``, a program reads it when one is selected. Under
        ``NONE`` there is none, so the read is still taken here, where it raises
        ``PackageNotInstalledError`` naming ``cryptography``.
        """
        return self._natively_decryptable(raw) and (
            self._crypto_usable() or self._decompressor is RarDecompressor.NONE
        )

    def _stored_data_cipher(
        self, raw: RarMemberInfo, password: str | bytes
    ) -> AesParams:
        """The AES key and IV for a :meth:`_natively_decryptable` member's data.

        A RAR 2.9-4 password with a character above U+FFFF has two forms, and the
        member's CRC32 over a decryption picks one (:meth:`RarKdfCache.rar3_for`)."""
        if self._archive.version == 5:
            enc = raw.file_encryption
            assert enc is not None and enc.iv is not None
            key = rar5_data_key(
                password, enc.salt, enc.kdf_count, kdf_cache=self._passwords.kdf_cache
            )
            return AesParams(key=key, iv=enc.iv)
        assert raw.rar3_salt is not None

        def reads(key: bytes, iv: bytes) -> bool:
            try:
                crc = self._decrypted_digest(raw, AesParams(key=key, iv=iv))
            except TruncatedError:
                return False
            return crc == raw.crc32

        key, iv = self._passwords.kdf_cache.rar3_for(
            password,
            raw.rar3_salt,
            reads,
            proof=raw.file_size >= PASSWORD_CONFIRM_MIN_VERIFIED_BYTES,
        )
        return AesParams(key=key, iv=iv)

    def _stored_natively_checkable(self, raw: RarMemberInfo) -> bool:
        """Whether a candidate password for ``raw`` can be judged by decrypting it here.

        The judge is the member's digest over the decrypted bytes
        (:meth:`_stored_check`). Every member goes to the decoder probe when
        ``cryptography`` is not installed.
        """
        return self._natively_decryptable(raw) and self._crypto_usable()

    def _stored_check(
        self, raw: RarMemberInfo, password: bytes
    ) -> tuple[bytes, PasswordConfirmVerdict]:
        """Judge ``password`` by the digest of a stored member it decrypts.

        Every wrong key decrypts a stored member to bytes of the right length, so only
        a digest can tell them apart; this pass is the full check, with no ``unrar``.
        With no digest, nothing can: the password is taken unconfirmed.
        """
        matches = self._stored_digest_matches(raw, password)
        if matches is False:
            raise _undecodable_with_candidate()
        verdict = (
            PasswordConfirmVerdict.CONFIRMED
            if matches and raw.file_size >= PASSWORD_CONFIRM_MIN_VERIFIED_BYTES
            else PasswordConfirmVerdict.INCONCLUSIVE
        )
        return password, verdict

    def _stored_digest_matches(
        self, raw: RarMemberInfo, password: str | bytes
    ) -> bool | None:
        """Whether ``password`` decrypts a stored member to bytes its CRC32 matches, or
        its BLAKE2sp when it records no CRC32; ``None`` when it records neither.

        A RAR5 digest the writer tweaked (``ConvertHashToMAC``) is compared after the
        same transform under this password's HashKey.
        """
        if raw.crc32 is None and raw.blake2sp_hash is None:
            return None
        digest = self._decrypted_digest(raw, self._stored_data_cipher(raw, password))
        if _crc_is_tweaked(raw):
            enc = raw.file_encryption
            assert enc is not None
            hash_key = rar5_hash_key(
                password, enc.salt, enc.kdf_count, kdf_cache=self._passwords.kdf_cache
            )
            digest = (
                convert_crc_to_mac(digest, hash_key)
                if isinstance(digest, int)
                else convert_blake2sp_to_mac(digest, hash_key)
            )
        return digest == (raw.blake2sp_hash if raw.crc32 is None else raw.crc32)

    def _decrypted_digest(self, raw: RarMemberInfo, params: AesParams) -> int | bytes:
        """The CRC32 of a stored member decrypted with ``params``, or its BLAKE2sp when
        it records no CRC32. Memory is one chunk."""
        blake2sp = Blake2sp() if raw.crc32 is None else None
        stage = open_aes_decrypt_stage(params, excluded=self._excluded)
        note_crypto_use(self._usage)
        view = self._direct_view(raw, raw.compress_size)
        crc = 0
        remaining = raw.file_size
        try:
            while remaining > 0:
                chunk = view.read(PASSWORD_CONFIRM_CHUNK_BYTES)
                if not chunk:
                    raise TruncatedError(
                        "The stored RAR member's data ended before its declared size"
                    )
                plain = stage.update(chunk)[:remaining]
                if blake2sp is None:
                    crc = zlib.crc32(plain, crc)
                else:
                    blake2sp.update(plain)
                remaining -= len(plain)
        finally:
            view.close()
        return crc if blake2sp is None else blake2sp.digest()

    def _unar_path_refusal(self) -> str | None:
        """Why ``unar`` cannot be handed this archive, or ``None`` when it can.

        Decided from the volume set alone, so it is the same for every member.
        """
        if self._spool.set_size() > 1 and (
            self._spool.volume0_parse_origin or self._archive.sfx_offset
        ):
            return (
                "unar does not find a RAR after a prefix, and a prefixed multi-volume "
                "set is not copied for it. Set RarOptions.decompressor to "
                "'unrar' to read it with RARLAB unrar."
            )
        if (
            self._archive.old_volume_naming
            and self._spool.set_size() > _UNAR_MAX_OLD_STYLE_VOLUMES
        ):
            return (
                f"unar reads at most {_UNAR_MAX_OLD_STYLE_VOLUMES} volumes of an "
                "old-style (.rar, .r00 ...) set and reports the rest as a damaged "
                "member. Set RarOptions.decompressor to 'unrar' to read it "
                "with RARLAB unrar."
            )
        return None

    def _unar_dictionary_cost_map(self) -> dict[int, _DictionaryCost]:
        """Each member's dictionary cost under ``unar``, keyed by ``id(member)``.

        Under ``unar`` the count is the declared size (see
        :func:`unar_dictionary_costs`), so both fields carry it.
        """
        return {
            id(member): _DictionaryCost(count, count, declarer)
            for member, (count, declarer) in zip(
                self._members, unar_dictionary_costs(self._archive), strict=True
            )
        }

    def _unar_archive_path(self, member: ArchiveMember | None) -> Path:
        """A path ``unar`` can open, in a directory that holds this archive alone
        (:meth:`RarSpool.unar_path`), or the refusal for a set ``unar`` cannot be
        handed (:meth:`_unar_path_refusal`)."""
        refusal = self._unar_path_refusal()
        if refusal is not None:
            raise self._unar_refused(member, refusal)
        return self._spool.unar_path(self._archive.sfx_offset)

    @override
    def _iter_members(self) -> Iterator[ArchiveMember]:
        yield from self._members
        self._after_last_member()

    def _after_last_member(self) -> None:
        """After the last member: raise the walk's terminal damage, or report what the
        walk found after the members."""
        if self._archive.open_error is not None:
            # Salvage mode: the error the default open raised (no signature, a
            # damaged main header), raised after the members salvage's search
            # found, with the other damage the walk met.
            error = self._archive.open_error
            message = error.raw_message
            for also in (self._archive.truncated, self._archive.damaged):
                if also is not None:
                    message += f"; also {also}"
            raise type(error)(
                message,
                archive_name=self._archive_name,
                source_format=ArchiveFormat.RAR,
            )
        if (
            self._archive.default_stop == "damaged"
            and self._archive.damaged is not None
        ):
            # Salvage mode: the default ends in this damage, and the cut only
            # salvage reached (a later volume, the rest of the file) comes after it.
            message = self._archive.damaged
            if self._archive.truncated is not None:
                message += f"; also {self._archive.truncated}"
            raise CorruptionError(
                message,
                archive_name=self._archive_name,
                source_format=ArchiveFormat.RAR,
            )
        if self._archive.truncated is not None:
            # Terminal damage after the prefix, so the listing keeps what the file
            # holds and reports the rest as missing (``members_report().error``).
            # Raised before the end-block diagnostics below: under a strict policy
            # emitting them first would replace this with a DiagnosticRaisedError
            # about lesser damage. A set can also have a damaged header (the walk
            # follows a split member past one): one error is raised, so its message
            # names both.
            message = self._archive.truncated
            if self._archive.damaged is not None:
                message += f"; also {self._archive.damaged}"
            raise TruncatedError(
                message,
                archive_name=self._archive_name,
                source_format=ArchiveFormat.RAR,
            )
        if self._archive.damaged is not None:
            # A member header failed its CRC after these members: the same terminal
            # damage after the prefix, reported as corruption rather than a cut.
            raise CorruptionError(
                self._archive.damaged,
                archive_name=self._archive_name,
                source_format=ArchiveFormat.RAR,
            )
        emit_end_block_missing(
            self._diagnostics_collector, self._archive_name, self._archive, self._in_set
        )
        emit_end_block_damaged(
            self._diagnostics_collector, self._archive_name, self._archive, self._in_set
        )
        emit_trailing_data(
            self._diagnostics_collector,
            self._archive_name,
            self._archive,
            self._in_set,
        )

    @property
    def _in_set(self) -> bool:
        """Whether this archive is a volume set, which decides how diagnostics name it."""
        return self._archive.is_volume or self._volume_count > 1

    def _skip_program_tail(self, resources: ProgramResources | None) -> None:
        """When a lone archive is stored as a resource of a PE program, keep as its
        trailing data only what follows the program (``ProgramResources.data_after``).
        The walk's offsets are the file's own for a lone archive, as the resources'
        are."""
        volumes = self._archive.trailing_data_volumes
        trailing = volumes.get(0)
        if resources is None or trailing is None or self._spool.set_size() > 1:
            return
        end = trailing.archive_end
        data_at = resources.data_after(end, end + trailing.offset)
        if data_at is None:
            del volumes[0]
        else:
            volumes[0] = trailing._replace(offset=data_at - end)

    def _check_header_metadata_budget(self) -> None:
        """Refuse names and comments whose weight, together, exceeds the metadata budget.

        The header walk has already held each member list to ``max_metadata_bytes``
        as it was built (``rar.headers._append_member``), which bounds the memory of
        the walk. This check is the total for the archive as it will be listed: it
        weighs every member of the final list again (``header_metadata_bytes``) and
        adds the archive comment, before any comment is decoded. It recomputes rather
        than reading the walk's running total because that total is kept per list and
        a comment or owner can reach a member after it was weighed: a RAR 1.5-4
        ``CMT`` or ``UOW`` service header attaches its comment or owner to the member
        before it (``_parse_rar3``), and a split member's parts merge after each
        volume weighed its own list.

        Each compressed comment expands to up to 64 KiB (256 KiB for a RAR 2.9-4
        ``CMT`` header), and ``max_members`` alone lets one archive carry a million
        of them. The header declares every ``unpacked_size`` up front, so the total
        is checked before anything is decoded, and a refused archive spawns no
        ``unrar`` at all. The declared size is a real bound on the decode, not a
        trusted attacker number: ``decompress_rar3_blob`` reads at most
        ``unpacked_size + 1`` bytes from ``unrar`` and discards a result of any other
        length. A comment whose packed bytes are more than its declared size counts
        those instead, since the listing holds them until the decode
        (``comment_metadata_bytes``).

        This bounds comment **bytes**, not the number of ``unrar`` spawns: comments
        that each declare a few bytes still cost one process apiece. Decoding every
        comment in a single ``unrar`` call is tracked separately.

        Refusing, rather than dropping the remaining comments to ``None`` the way an
        undecodable comment is dropped, is the maintainer's ruling (#353, finding F12):
        ``max_metadata_bytes`` means retained metadata on every format, and an over-budget
        listing raises on all of them.
        """
        total = comment_metadata_bytes(self._archive.comment) + sum(
            header_metadata_bytes(info) for info in self._archive.members
        )
        check_metadata_budget(
            self._config.listing_limits,
            total,
            detail=f"RAR names and comments hold or declare {total} bytes",
            owner=self._nest.refusal_stamp,
        )

    def _resolve_rar3_comment(self, comment: str | _Rar3Comment | None) -> str | None:
        """Return a decoded compressed comment, dropping unavailable/invalid payloads.

        The comment is a RAR 1.5-2.x COMMENT subblock or a compressed RAR 2.9-4
        ``CMT`` SERVICE header (:class:`_Rar3Comment`).
        """
        if not isinstance(comment, _Rar3Comment):
            return comment
        if self._decompressor is RarDecompressor.NONE:
            # Decoding it would run a program, which the caller ruled out.
            return None
        if CompressionAlgorithm.RAR in self._config.formats.exclude:
            # The caller turned RAR's own decoder off, so the comment stays unread,
            # as without a program.
            return None
        # The selected program decodes the comment, ``unar`` included, without the
        # member refusals of ``UnarRarPolicy``: the CRC16 check below catches any wrong
        # or missing output, and a comment that fails it is dropped either way.
        # ``unar`` 1.10.1 decodes the RAR 1.5 comments of ``rar15-comment.rar``
        # correctly, though it returns nothing for that archive's first member.
        try:
            unpacked = decompress_rar3_blob(
                open_pipe=(
                    functools.partial(
                        open_unrar_p, program=self._unrar_program, usage=self._usage
                    )
                    if self._unar_policy is None
                    else functools.partial(
                        _open_unar_blob_pipe,
                        program=self._unar_program,
                        usage=self._usage,
                    )
                ),
                extract_version=comment.extract_version,
                compress_type=comment.compress_type,
                packed=comment.packed,
                unpacked_size=comment.unpacked_size,
                flags=comment.flags,
                crc16=comment.crc16,
            )
        except (
            OSError,
            PackageNotInstalledError,
            ReadError,
            ResourceUnavailableError,
            subprocess.SubprocessError,
        ):
            # An undecodable comment degrades to None rather than sinking the
            # listing. That includes a program that could not start for a reason
            # other than its absence (``spawn_for_stdout``): a shortage of
            # descriptors, memory or processes is ``ResourceUnavailableError``, a
            # command line the system refuses is ``ReadError``. The spawn is the only
            # source of an archivey error here, so ``ReadError`` hides nothing else.
            return None
        if unpacked is None:
            return None
        if comment.crc32 is not None:
            if zlib.crc32(unpacked) != comment.crc32:
                return None
        elif zlib.crc32(unpacked) & 0xFFFF != comment.crc16:
            return None
        return decode_rar3_cmt_text(
            unpacked, utf16=comment.utf16, encoding=self._names.codec
        )

    def _to_member(self, info: RarMemberInfo, index: int) -> ArchiveMember:
        """Type one member. ``index`` is its position in the walk, the id registration
        stamps, so the diagnostics raised here can name it before it has one."""
        member_type = self._member_type(info)
        version_history = info.is_file_version_history()
        presented = _presented_filename(info)
        member_comment = info.comment
        assert not isinstance(member_comment, _Rar3Comment)
        name = normalize_member_name(
            presented,
            member_type,
            backslash_is_separator=True,
        )
        # raw_name keeps archive-stored path bytes (RAR5 has no ``;n`` in header;
        # RAR3 may store ``path;n`` bytes — we do not rewrite them).
        raw_name = (
            info.orig_filename
            if info.orig_filename is not None
            else info.filename.encode("utf-8", errors="surrogateescape")
        )
        extra, link_target = _rar_member_extra_and_link(info)
        host_os = info.host_os
        create_system = (
            _RAR_HOST_OS_TO_CREATE_SYSTEM.get(host_os, CreateSystem.UNKNOWN)
            if host_os is not None
            else CreateSystem.UNKNOWN
        )
        mode: int | None = None
        windows_attrs: int | None = None
        if info.mode is not None:
            # RAR5 stores attr as a vint (hostile values can exceed C unsigned long).
            # Unix: ArchiveMember.mode is the low 12 permission bits, what
            # stat.S_IMODE keeps; masked directly, as TAR does, since S_IMODE refuses
            # a value wider than its C type with OverflowError.
            # Win32: FILE_ATTRIBUTE_* is a 32-bit field.
            if host_os == _RAR_HOST_OS_UNIX:
                mode = info.mode & 0o7777
            elif host_os == _RAR_HOST_OS_WIN32:
                windows_attrs = info.mode & 0xFFFFFFFF

        owner = info.owner if info.owner is not None else _NO_OWNER
        member = ArchiveMember(
            type=member_type,
            name=name,
            raw_name=raw_name,
            # An unknown redirect's size field is its target's length. A symlink keeps
            # that as its size, as every format lists a link; an unknown redirect is
            # not a link and holds no data, so it has no size (DR-25's OTHER).
            # A payload file no header part sizes lists no size until a verified
            # read fills it in (``_size_left_unknown``).
            size=(
                None
                if info.has_unknown_redirect() or _size_left_unknown(info)
                else info.file_size
            ),
            compressed_size=info.compress_size,
            modified=info.mtime,
            accessed=info.atime,
            created=_rar_created(info),
            ctime=_rar_ctime(info),
            mode=mode,
            uid=owner.uid,
            gid=owner.gid,
            uname=owner.uname,
            gname=owner.gname,
            compression=_compression_for(info),
            # Fails closed: a member whose header stopped before the encryption
            # record could be ruled out is presented as encrypted. Answering
            # "not encrypted" from a header nobody finished reading is a wrong
            # answer rather than a missing one, which is the class this library
            # ranks worst. ``_archive_has_encryption`` deliberately does *not*
            # follow.
            is_encrypted=info.is_encrypted or info.encryption_unknown,
            is_current=not version_history,
            create_system=create_system,
            windows_attrs=windows_attrs,
            hashes=_member_hashes(info),
            link_target=link_target,
            comment=member_comment,
            extra=extra,
            _raw=info,
        )
        if _size_left_unknown(info) and info.is_payload_file():
            # A verified full read fills ``size`` in (``fill_size``): not final yet.
            # Nothing fills a hard link's or a file copy's, which hold no data.
            member._size_unread = True
        self._emit_member_diagnostics(info, member, presented, index)
        return member

    def _emit_member_diagnostics(
        self, info: RarMemberInfo, member: ArchiveMember, presented: str, index: int
    ) -> None:
        """Name-normalization, dropped-header-record, invalid-timestamp and
        tweaked-digest diagnostics.

        All attach onto ``member`` (``attach_to_member=True``) and can raise
        under a strict collector, so this must run before ``_to_member`` returns.
        """
        if info.found is not None:
            emit_member_found(
                self._diagnostics_collector,
                self._archive_name,
                self._in_set,
                self._salvage_mode,
                info,
                info.found,
                member,
                index,
            )
        emit_member_name_normalized(
            self._diagnostics_collector,
            member=member,
            presented_name=presented,
            archive_name=self._archive_name,
            member_id=index,
        )
        emit_header_record_diagnostics(
            self._diagnostics_collector,
            self._archive_name,
            info,
            member.name,
            member,
            index,
        )
        if info.is_directory and (member.size or member.compressed_size):
            # rar writes directories with no data and unrar skips any it finds (its
            # directory branch returns before the data). Say so; a read delivers it.
            self._emit_directory_data_ignored(member, index)
        if EXTRA_SPECIAL_FILE_TYPE in member.extra and member.type is MemberType.FILE:
            self._emit_special_file_has_data(member, index)
        if info.has_unknown_redirect():
            emit_unknown_redirect(
                self._diagnostics_collector, self._archive_name, info, member, index
            )
        if info.rar3_fallback_encoding is not None:
            self._emit_name_fallback_encoding(
                member, index, codec=info.rar3_fallback_encoding, format_label="RAR"
            )
        elif info.rar5_algorithm_version is not None and not _is_strict_utf8(
            info.orig_filename
        ):
            # The name holds surrogate escapes (``rar5._parse_rar5_file_block``),
            # whether or not it is reported. Set before the report, which can raise
            # under ``STRICT``. ``_name_fallback_reported`` says this reader settled
            # what to report about the name, so a plugin that lists the RAR through
            # ``open_nested`` adds no fallback report (``_report_listed``).
            member.name_encoding = "surrogateescape"
            member._name_fallback_reported = True
            if not _rar5_name_is_utf8(info.orig_filename):
                # RAR5 declares every name UTF-8 and no RARLAB writer stores other
                # bytes (dev-docs/investigations/name-encoding-mismatch-writers.md),
                # so there is no code page to try: the name keeps its escapes.
                self._emit_name_encoding_mismatch(
                    member,
                    index,
                    codec="surrogateescape",
                    declared="RAR5 member name is declared UTF-8",
                    how="kept with surrogate escapes",
                )
        for issue in info.timestamp_issues:
            field = _timestamp_field_name(info, issue.field)
            self._emit_timestamp_invalid(member, index, replace(issue, field=field))
        # Pure; same predicate ``_rar_member_extra_and_link`` uses for extra keys.
        if not _crc_is_tweaked(info) or self._passwords.candidates.has_passwords():
            return
        # No password and no provider to ask → no read can forward-transform; surface
        # as unverifiable digests.
        for algo, present in (
            (HashAlgorithm.CRC32, info.crc32 is not None),
            (HashAlgorithm.BLAKE2SP, info.blake2sp_hash is not None),
        ):
            if not present:
                continue
            self._diagnostics_collector.emit(
                code=DiagnosticCode.DIGEST_UNVERIFIABLE,
                message=(
                    f"Cannot verify tweaked RAR5 {algo} without a password "
                    f"(ConvertHashToMAC); skipping integrity check for it."
                ),
                context=DigestContext(
                    archive_name=self._archive_name,
                    member_name=member.name,
                    member_id=index,
                    algorithm=algo.value,
                    reason="tweaked_checksum",
                ),
                member=member,
                attach_to_member=True,
                logger=integrity_logger,
            )

    def _lost_chain_error(
        self, member: ArchiveMember, info: RarMemberInfo
    ) -> CorruptionError | None:
        """Why a program cannot decode this found member, or ``None``: its solid
        stream runs through bytes salvage lost (``after_lost``).

        Decided from the listing, before any program runs, by the members' own solid
        flags, which the decoder follows whatever the main header says. A stored
        plaintext or stored encrypted member is read by archivey itself before this is
        asked. From the member back, the first member that restarts the decoder ends the
        stream (:func:`restarts_decoder`). A stored member with a clear flag, asked for
        itself, needs none before it. A damaged header's flag ends it too: ``unrar``
        decodes from the header as read, and that member's data is still checked by its
        own CRC and the walk's damage mark. Lost bytes before any member up to that one,
        that one excluded, break the stream. An unconfirmed member claims nothing, so
        the member found after it is past lost bytes too (``after_lost``): a stream
        through it is refused here, before any program runs.
        """
        if info.found is None:
            return None
        members = self._archive.members
        position = self._member_position(member)
        if info.is_stored and not info.file_solid:
            return None
        while True:
            current = members[position]
            if restarts_decoder(current):
                return None
            lost = current.after_lost
            if lost is not None:
                return CorruptionError(
                    f"RAR member {quoted(member.name)} cannot be decoded: salvage "
                    f"found it past damage, and its solid stream runs through {lost}, "
                    "which salvage could not read. Its data depends on the decoder "
                    "state those bytes left.",
                    archive_name=self._archive_name,
                    member_name=member.name,
                    source_format=ArchiveFormat.RAR,
                )
            if position == 0:
                return None
            position -= 1

    def _resolve_file_copies(self) -> None:
        """Point each RAR5 file copy's ``link_target_member`` at its source.

        The source is the latest member before the copy whose name the stored target
        names (read as a hard link's target is: archive-root relative), and it must be a
        ``FILE``. A target that ``..``-escapes the archive root names no source
        (``within_root``): extraction writes a copy from its source's bytes and does not
        refuse it for a refused source, as it refuses a hard link. ``rar`` always writes
        the source first, and ``unrar`` copies from a file it has already extracted, so
        only earlier members count; that also rules out a copy of itself and any cycle.
        A source that is itself a copy stands for its own source, so a chain collapses
        to the one member that holds the bytes. A copy left unresolved stays listed and
        raises ``LinkTargetNotFoundError`` when read (:meth:`_open_file_copy`).
        """
        latest: dict[str, ArchiveMember] = {}
        for member in self._members:
            raw = member._raw
            assert isinstance(raw, RarMemberInfo)
            if raw.is_file_copy() and member.link_target:
                target_name = resolve_link_target_name(
                    member.name,
                    member.link_target,
                    MemberType.HARDLINK,
                    within_root=True,
                )
                source = latest.get(target_name) if target_name is not None else None
                if source is not None and source.type is MemberType.FILE:
                    source_raw = source._raw
                    assert isinstance(source_raw, RarMemberInfo)
                    member.link_target_member = (
                        source.link_target_member
                        if source_raw.is_file_copy()
                        else source
                    )
                    _share_unknown_copy_size(member, member.link_target_member)
            latest[member.name] = member

    def _open_file_copy(
        self,
        member: ArchiveMember,
        kept: Callable[[ArchiveMember], BinaryIO | None] | None = None,
    ) -> MemberStreamParts:
        """Serve a RAR5 file copy from its source member.

        A copy carries no data stream: ``unrar p`` emits nothing for it in a full run
        and ``unar`` emits nothing at all, so the bytes are the source's, read and
        verified as the source. The copy's own CRC32 covers zero bytes
        (``_member_hashes``); its declared size must match the source's, or the copy
        would read as a different length than it lists.

        A solid pass passes ``kept``, which returns the source's bytes as the pass
        decoded them (:class:`FileCopySources`), or ``None`` when it did not keep
        them; only then is the source opened by name, which decodes the solid stream
        again up to it.
        """
        source = member.link_target_member
        if source is None:
            raise LinkTargetNotFoundError(
                "The source of this RAR file copy is not an earlier file member of "
                "the archive",
                reason=LinkTargetNotFoundReason.UNRESOLVED,
                archive_name=self._archive_name,
                member_name=member.name,
                link_target=member.link_target,
            )
        # Equal when either is unknown: ``_share_unknown_copy_size`` lists the one
        # size, and a read of the source fills only the source.
        if None not in (source.size, member.size) and source.size != member.size:
            raise CorruptionError(
                f"This RAR file copy declares {member.size} bytes but its source "
                f"{quoted(source.name)} declares {source.size}.",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        # The copy's data is the source's, so the source's method decides, even where
        # the copy was checked before its source was known.
        self._check_member_method(source)
        stream = kept(source) if kept is not None else None
        if stream is None:
            return self._open_member(source)
        # Checked as the source's bytes from the pipe are; not counted as decoded
        # output, since the pass already counted them once.
        with _close_on_error(stream):
            hashes, vsize, transforms, verify_member = self._payload_verify_args(source)
        return self._member_parts(
            self._watch_unverified(stream, source),
            member.name,
            size=member.size,
            track_output=False,
            expected_hashes=hashes,
            expected_size=vsize,
            digest_transforms=transforms,
            verify_member=verify_member,
            # Fills the source, whose bytes these are (``_share_unknown_copy_size``).
            fill_size=vsize is None,
            digest_error=self._content_error(source),
        )

    def _file_copy_sources(self, copies: FileCopyPass) -> FileCopySources | None:
        """What a solid pass keeps for its file copies, or ``None`` when it keeps nothing:
        it has no copies, or it yields none of their streams."""
        if not copies.streams:
            return None
        sources: dict[int, ArchiveMember] = {}
        counts: dict[int, int] = {}
        for m in self._members:
            if (
                isinstance(m._raw, RarMemberInfo)
                and m._raw.is_file_copy()
                and (source := m.link_target_member) is not None
                and copies.yields(m)
            ):
                sources[id(source)] = source
                counts[id(source)] = counts.get(id(source), 0) + 1
        if not sources:
            return None
        keep_source = copies.keep_source
        return FileCopySources(
            counts,
            self._spool.try_reserve,
            self._spool.release,
            keep=None if keep_source is None else lambda key: keep_source(sources[key]),
        )

    def _pass_file_copy_stream(
        self,
        member: ArchiveMember,
        sources: FileCopySources | None,
        advance_past: Callable[[int], object],
        pass_costs: dict[int, _DictionaryCost],
    ) -> ArchiveStreamImpl:
        """A solid pass's lazy stream for a file copy, served from its kept source."""

        def kept(source: ArchiveMember) -> BinaryIO | None:
            if sources is None:
                return None
            # Reaching the source may start the pass's process or decode through
            # it, so the source's dictionary is checked as its own read would be.
            cost = pass_costs.get(id(source))
            if cost is not None:
                self._check_dictionary_memory(source, cost)
            return sources.open(id(source), advance_past)

        # Not registered: the pass holds the live-stream slot for all of its streams
        # (``_iter_stream_members``).
        return self._wrap_member_stream(
            member.name,
            lambda: self._open_file_copy(member, kept),
            size=member.size,
            # ``_open_file_copy`` returns parts; see _lazy_member_stream.
            track_output=False,
            seekable=self._seek_declared(),
        )

    @staticmethod
    def _member_type(info: RarMemberInfo) -> MemberType:
        if info.has_unknown_redirect():
            # ``unrar`` creates nothing for it, under the directory flag too, and its
            # pipe carries no bytes for it.
            return MemberType.OTHER
        if info.is_directory:
            return MemberType.DIRECTORY
        if info.is_file_copy():
            # Extracted as an independent file, as ``unrar`` does, not as a link.
            return MemberType.FILE
        if info.is_hardlink_or_copy:
            return MemberType.HARDLINK
        if info.is_symlink:
            return MemberType.SYMLINK
        if _rar_special_file_type(info) is not None and info.file_size == 0:
            # A device, FIFO or socket with no data, typed OTHER as in every format.
            # rar itself skips these when archiving; only a hand-built header carries
            # one. With data the entry is a FILE, its bytes the content (DR-25);
            # ``extra["special_file_type"]`` keeps the stored type either way.
            return MemberType.OTHER
        return MemberType.FILE

    @override
    def _iter_with_data(
        self, copies: FileCopyPass = DEFAULT_FILE_COPY_PASS
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        if self._decompressor is RarDecompressor.NONE:
            # With no program, each member is read directly or refused on its own.
            yield from super()._iter_with_data(copies)
            return
        if not self._archive.is_solid:
            yield from self._iter_nonsolid_with_batches(copies)
            return
        if self._unar_policy is not None:
            yield from self._iter_solid_with_unar(self._unar_policy, copies)
            return

        # Bare ``unrar p`` omits ``-ver`` history from the ALL pipe; pass ``-ver``
        # when any versioned payload FILE is present so demux stays aligned.
        version_control = any(
            info.is_payload_file() and info.is_file_version_history()
            for info in walked_members(self._archive.members)
        )

        groups = self._solid_pass_groups()
        # A stream source's pass: one unrar run fed rolling volumes, or runs of
        # whole solid streams each copied whole. A pass the old route reads as one
        # copy of the whole archive keeps that copy when it fits the spool limit:
        # rolling volumes save no disk there, and measured on 4,000 members of
        # 250 B from a BytesIO they took 612 ms against 456 ms for the whole copy,
        # as they read every header again.
        runs = None if groups is None else self._solid_pass_run_plan(groups)
        rolling = (
            groups is not None
            and (runs is not None or not self._whole_copy_fits())
            and self._rolling_ok()
        )
        if rolling:
            runs = None

        def _spawn() -> BinaryIO:
            password = self._archive_data_password()
            if rolling:
                assert groups is not None
                return self._start_rolling(
                    self._pass_entries([i for g in groups for i in g.indices]),
                    name=self._members[groups[0].start].name,
                    what="one volume of the archive's packed bytes",
                    password=password,
                    mask=None,
                    solid=True,
                    named_member=False,
                    # As for the original archive's pipe (below).
                    has_hash=True,
                    password_in_doubt=self._any_password_in_doubt,
                    holds_undecryptable=self._any_encryption_damaged,
                )
            if runs is not None:
                return _SolidPassPipe(self._solid_pass_runs(runs, password))
            path = self._spool.ensure_archive_path()
            proc, stdout = open_unrar_p(
                path,
                password=password,
                version_control=version_control,
                rar5=self._archive.version == 5,
                program=self._unrar_program,
                usage=self._usage,
            )
            # Each payload member in the pipe is verified individually (CRC/BLAKE2sp
            # and declared length via fused ArchiveStream verify), so the pipe-level
            # unrar exit code is redundant for corruption and is suppressed here to
            # avoid legacy-format false positives; wrong-password (11) still maps,
            # and so does RAR4's wrong-password exit 2/3 with nothing emitted,
            # which is why the pipe is told whether a password is in doubt.
            return _UnrarOwnedStream(
                stdout,
                proc,
                has_verifiable_hash=True,
                password_in_doubt=self._any_password_in_doubt,
                holds_undecryptable=self._any_encryption_damaged,
            )

        pipe_offset: int | None = 0
        # Members of unknown size whose bytes sit in the pipe ahead of the cursor.
        unplaced: list[ArchiveMember] = []
        # The members salvage found: a second pipe, started on the first read of
        # one of them (``_found_pass_plan``).
        found_pass = self._found_pass_plan()
        found_block: SolidBlockReader | None = None

        def _found_pipe() -> SolidBlockReader:
            nonlocal found_block
            if found_block is None:
                assert found_pass is not None
                found_block = self._runs_block(found_pass.runs)
            return found_block

        def _plan_found(
            member: ArchiveMember, raw: RarMemberInfo, size: int | None
        ) -> Callable[[], BinaryIO] | None:
            offset = None if found_pass is None else found_pass.offsets.get(id(raw))
            if found_pass is None or offset is None or size is None:
                # Served as ``open()`` serves it.
                return None
            cost = found_pass.costs[id(member)]

            def _from_found() -> BinaryIO:
                self._check_dictionary_memory(member, cost)
                stream = _found_pipe().open_member(offset, size, lazy=True)
                return self._watch_unverified(stream, member)

            return _from_found

        # A member placed in the output failed its check (``_plan``).
        output_in_doubt = False
        run_starts: set[int] | None = None
        # The outputs the pass reads after that (``_RestOutputs``), planned at the
        # first failure.
        rest: _RestOutputs | None = None

        def _start_rest_run(outputs: _RestOutputs, position: int, sound: int) -> None:
            """Make ``outputs.groups[position]`` the start of the next output."""
            if outputs.block is not None:
                # The driver has closed every stream cut from it.
                outputs.block.close()
                outputs.block = None
            groups = outputs.groups
            run, after = self._rest_run(groups, position, sound)
            stop = groups[after].start if after < len(groups) else len(self._members)
            outputs.run, outputs.after, outputs.stop = run, after, stop
            outputs.sound = sound
            outputs.costs = self._stream_pass_costs([run], span=range(run.start, stop))

        def _move_to_rest(raw: RarMemberInfo) -> bool:
            """Start a new output at ``raw``, which starts a solid stream. ``False``
            when a synthetic archive cannot hold the streams left: the pass then
            stays in the output it has."""
            nonlocal rest
            if rest is None:
                rest = self._rest_outputs()
            first = rest.index_of[id(raw)]
            position = bisect.bisect_left(rest.starts, first)
            if first <= rest.blocked_through or position == len(rest.groups):
                return False
            # Nothing is known to be sound from here on, so this output holds one
            # stream (``_rest_run``).
            _start_rest_run(rest, position, 0)
            return True

        def _next_rest_run(raw: RarMemberInfo) -> bool:
            """Start the next output when ``raw`` is past the end of the one the
            pass reads after a failure.

            The output starts at the stream that holds ``raw``, which need not be
            the next one: the pass plans no member of a stream that holds only a
            member ``unrar p`` writes nothing for though it has packed data (a RAR
            1.5-4 symlink, a redirect of an unknown type), and such a stream is
            stepped over. The output before it read to its end, so its packed
            bytes count as sound for the size of this one, unless a member of it
            failed (``output_in_doubt``, which this start settles)."""
            nonlocal output_in_doubt
            if rest is None or rest.run is None:
                return False
            index = rest.index_of[id(raw)]
            if index < rest.stop:
                return False
            # ``index >= rest.stop``, the start of ``groups[rest.after]``.
            position = bisect.bisect_right(rest.starts, index) - 1
            sound = 0 if output_in_doubt else rest.sound + rest.run.packed
            output_in_doubt = False
            _start_rest_run(rest, position, sound)
            return True

        def _from_rest(member: ArchiveMember, offset: int, size: int) -> _OtherOutput:
            outputs = rest
            assert outputs is not None and outputs.run is not None
            cost = outputs.costs[id(member)]
            run = outputs.run

            def _open_rest() -> BinaryIO:
                self._check_dictionary_memory(member, cost)
                # The driver closes a member's stream before it plans the next
                # member, so the output is still this member's.
                assert outputs.run is run
                if outputs.block is None:
                    outputs.block = self._runs_block([run])
                stream = outputs.block.open_member(offset, size, lazy=True)
                return self._watch_unverified(stream, member)

            return _OtherOutput(_open_rest)

        def _run_starts() -> set[int]:
            nonlocal run_starts
            if run_starts is None:
                run_starts = solid_run_starts(
                    info for info in self._archive.members if info.found is None
                )
            return run_starts

        def _on_member_error(member: ArchiveMember, error: ArchiveyError) -> None:
            nonlocal output_in_doubt
            raw = member._raw
            assert isinstance(raw, RarMemberInfo)
            # A stored member's output is a copy of its packed bytes, so its
            # length holds when its digest fails. The verdict may come mapped to
            # a password error.
            if raised_from_corruption(error) and not self._can_direct_read(raw):
                output_in_doubt = True

        def _plan(
            member: ArchiveMember, raw: RarMemberInfo, size: int | None, _: bool
        ) -> int | Callable[[], BinaryIO] | None:
            # ``None`` serves the member as ``open()`` does, outside the pipe.
            if raw.found is not None:
                # Salvage found it past damage: the pipe over the original archive
                # holds no bytes for it, and the found pipe may.
                return _plan_found(member, raw, size)
            unknown_version = raw.unknown_compression_version()
            if unknown_version is not None:
                # ``unrar p`` writes nothing for it ("Unknown method") and raises
                # on its first read.
                def _refused() -> BinaryIO:
                    raise self._unknown_compression_error(member, unknown_version)

                return _refused
            if id(raw) in self._solid_after_undecodable:
                # ``unrar p`` stopped at the unknown member, so the pipe holds
                # nothing for this one. Served as ``open()`` serves it: read by
                # archivey when stored, refused as unsupported otherwise.
                return None
            # ``unrar p`` writes every other payload member, in listing order.
            nonlocal pipe_offset, output_in_doubt
            if output_in_doubt and id(raw) in _run_starts():
                # A member before this one failed its check, and a damaged solid
                # stream can decode to another length than its headers say: 22
                # bytes for 1680 were measured. The members left in that stream
                # are lost either way and fail from the output. This one starts a
                # stream that may be sound, and its place in the output is not
                # known any more. The pass leaves that output and starts one at
                # this member (``_RestOutputs``), so each later stream is still
                # decoded once. Where that output cannot be made the pass stays
                # in the one it has, and the later members fail from it.
                output_in_doubt = False
                moved = _move_to_rest(raw)
            else:
                moved = False
            if moved or _next_rest_run(raw):
                pipe_offset = 0
                unplaced.clear()
            if size is None:
                # The output is split by size, so a member of unknown size
                # (``_size_left_unknown``) has no place in it. It is served as
                # ``open()`` serves it, by its own run, which decodes its solid
                # stream again. The cursor waits for its size.
                unplaced.append(member)
                return None
            if pipe_offset is not None:
                for earlier in unplaced:
                    measured = self._measured_size(earlier)
                    if measured is None:
                        # Its own read failed: nothing after it can be placed, and
                        # each later member gets its own run.
                        pipe_offset = None
                        break
                    pipe_offset += measured
                unplaced.clear()
            if pipe_offset is None:
                return None
            member_offset = pipe_offset
            room, sliced = self._output_room(member, raw, size)
            pipe_offset += room
            if not sliced:
                return None
            if rest is not None and rest.run is not None:
                return _from_rest(member, member_offset, size)
            return member_offset

        try:
            yield from self._drive_solid_pass(
                copies,
                _spawn,
                _plan,
                costs=None if runs is None else self._stream_pass_costs(runs),
                on_member_error=_on_member_error,
            )
        finally:
            try:
                if found_block is not None:
                    found_block.close()
            finally:
                if rest is not None and rest.block is not None:
                    rest.block.close()

    def _output_room(
        self, member: ArchiveMember, info: RarMemberInfo, size: int
    ) -> tuple[int, bool]:
        """How many bytes of a solid pass's output are this payload member's, by its
        header, and whether the pass may read the member from them; ``open()``'s way
        serves it otherwise.

        A member with no digest is not read from them: if it decodes to fewer bytes
        than its header says, its place in the output runs into the next member's
        bytes, and nothing would show it. Its own run ends where its output does.
        """
        if not has_packed_data(info):
            # ``unrar`` writes nothing for it, whatever size it declares.
            return 0, False
        if (
            self._can_direct_read(info)
            and self._stored_sizes_error(member, info) is not None
        ):
            # ``open()`` refuses it. ``unrar`` writes the smaller of the two sizes.
            return min(info.compress_size, info.file_size), False
        return size, has_stored_digest(info)

    def _stream_pass_costs(
        self, runs: list[_PassRun], *, span: range | None = None
    ) -> dict[int, _DictionaryCost]:
        """:meth:`_pass_dictionary_costs` when each run of solid streams gets its
        own ``unrar`` (:class:`_SolidPassPipe`): a member pays for its run alone.

        Within a run ``unrar`` keeps the largest window so far across streams, as
        it does over the whole archive, so the walk resets only where a run starts.
        ``span`` is the archive indices to walk, by default all of them: the
        members of ``runs`` when it starts at the first run's start.
        """
        members = self._archive.members
        starts = {run.start for run in runs}
        costs: dict[int, _DictionaryCost] = {}
        window = decoded = 0
        declarer = -1
        for index in range(len(members)) if span is None else span:
            member = self._members[index]
            info = members[index]
            if index in starts:
                window = decoded = 0
                declarer = -1
            if not uses_no_dictionary(info):
                if info.dictionary_size > window or declarer < 0:
                    window, declarer = info.dictionary_size, index
                decoded += info.file_size
            costs[id(member)] = _DictionaryCost(min(window, decoded), window, declarer)
        return costs

    def _nonsolid_pass_batches(self) -> list[_NonsolidBatch]:
        """The batches a pass over a nonsolid archive reads with one ``unrar`` each.

        A batch holds consecutive members ``unrar`` would read one at a time
        (compressed, with a CRC32 and their data in reach), all plaintext or all
        encrypted under one password (:func:`_batch_password_key`), up to
        :data:`_SYNTHETIC_IN_PLACE_THRESHOLD` packed bytes; a member larger than
        that, and a batch of one, keep their own read. So does a member whose
        dictionary is over ``max_decoder_memory``: ``unrar`` decodes a batch's
        members past the one read, so each must fit before the run starts, and the
        member read alone is refused as ``open()`` refuses it. So does a member
        whose own solid flag is set: ``unrar`` honours that flag even when the MAIN
        header is not solid, so in a batch it would decode on top of the member
        before it, where read alone it decodes on an empty window. Every other
        member is read as ``open()`` reads it and takes no place in a batch's
        output.
        """
        if self._unar_policy is not None:
            return []
        # Under 64 MiB packed, so a RAR 1.5-4 header always holds the sizes.
        cap = _SYNTHETIC_IN_PLACE_THRESHOLD
        limit = self._config.decoder_limits.max_decoder_memory
        batches: list[_NonsolidBatch] = []
        current = _NonsolidBatch([], [], [], 0)
        for index, member in enumerate(self._members):
            info = member._raw
            if not isinstance(info, RarMemberInfo):
                continue
            key = _batch_password_key(info) if info.is_encrypted else None
            if not (
                member.is_file
                and info.is_payload_file()
                and has_packed_data(info)
                and not info.is_file_copy()
                and not info.file_solid
                and (
                    not info.is_encrypted
                    or (key is not None and not self._decrypts_natively(info))
                )
                and not info.encryption_unknown
                and info.crc32 is not None
                # The batch's output is split by size: a member of unknown size
                # keeps its own read, which runs to the end of its data.
                and member.size is not None
                and info.unknown_compression_version() is None
                and not self._can_direct_read(info)
                and _data_is_reachable(info)
                and info.compress_size <= cap
                and (limit is None or self._dictionary_costs[id(member)].count <= limit)
                and self._missing_data_error(member, info) is None
                and self._cut_data_error(member, info) is None
            ):
                continue
            if key != current.key or (
                current.indices and current.packed + info.compress_size > cap
            ):
                batches.append(current)
                current = _NonsolidBatch([], [], [], 0, key)
            current.indices.append(index)
            current.sizes.append(_member_stream_size(member))
            current.crcs.append(info.crc32)
            current.packed += info.compress_size
        batches.append(current)
        return [batch for batch in batches if len(batch.indices) > 1]

    def _batch_password(
        self, batch: _NonsolidBatch, member: ArchiveMember
    ) -> str | None:
        """The password of an encrypted ``batch``, found for ``member``, the one being
        opened, as its own read finds it: raising what that raises.

        ``None`` when nothing proves it reads the batch. A run given a wrong password
        prints nothing, or garbage, and only the member's own read tells that from
        damage. A RAR5 PswCheck, and the headers of an ``-hp`` archive, are proof; for
        any other RAR 1.5-4 member it is the CRC32 of the batch's smallest member,
        decoded once.
        """
        password = self._member_data_password(member)
        if password is None or self._archive.has_header_encryption:
            return password
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        if raw.file_encryption is not None:
            return password
        position = min(
            range(len(batch.sizes)),
            # A CRC32 over fewer bytes confirms nothing.
            key=lambda i: (
                batch.sizes[i] < PASSWORD_CONFIRM_MIN_VERIFIED_BYTES,
                batch.sizes[i],
            ),
        )
        reference = self._members[batch.indices[position]]
        try:
            probe, full_check, cleanup = self._unchecked_password_checks(reference)
            try:
                _, verdict = (full_check or probe)(password.encode("utf-8"))
            finally:
                cleanup()
        except ArchiveyError:
            return None
        return password if verdict is PasswordConfirmVerdict.CONFIRMED else None

    def _nonsolid_batch_run(
        self, batch: _NonsolidBatch, password: str | None
    ) -> tuple[BinaryIO, Callable[[], None]]:
        """Start ``unrar`` on ``batch``'s synthetic archive, its output held to the
        batch's plan by :class:`_CheckedRun`. An encrypted batch with no ``password``
        that is known to read it, a batch whose file does not fit the spool limit, or
        whose headers cannot be written, gets a run that reads nothing, tainted: its
        members are then read one at a time, each as ``open()`` reads it. So does one
        whose file or ``unrar`` fails to start: each member read alone then raises what
        it raises."""
        if batch.key is not None and password is None:
            return _CheckedRun(None, batch), _no_cleanup
        members = self._archive.members
        try:
            for position, index in enumerate(batch.indices):
                if password is not None and _crc_is_tweaked(members[index]):
                    # One password reads the whole batch (:func:`_batch_password_key`).
                    spec = self._tweaked_verify_spec_for(members[index], password)
                    assert spec is not None
                    transform = spec[1][HashAlgorithm.CRC32]
                    batch.crc_transforms[position] = transform
            return self._start_nonsolid_batch_run(batch, password)
        except Exception:  # noqa: BLE001 - the members read alone report it
            return _CheckedRun(None, batch), _no_cleanup

    def _start_nonsolid_batch_run(
        self, batch: _NonsolidBatch, password: str | None
    ) -> tuple[BinaryIO, Callable[[], None]]:
        members = self._archive.members
        version = self._archive.version
        charge = SyntheticArchive.overhead(version) + sum(
            member_size_bound(members[index], position)
            for position, index in enumerate(batch.indices)
        )
        with self._spool.lock:
            if not self._spool.budget(None).try_reserve(charge):
                return _CheckedRun(None, batch), _no_cleanup
        synthetic: SyntheticArchive | None = None

        def cleanup() -> None:
            if synthetic is not None:
                synthetic.close()
            with self._spool.lock:
                self._spool.budget(None).release(charge)

        # The file is made inside the ``try``: a temporary file that cannot be
        # made must give the charge back too.
        try:
            synthetic = SyntheticArchive(version)
            synthetic.append(self._pass_entries(batch.indices))
            proc, stdout = open_unrar_p(
                synthetic.path,
                password=password,
                version_control=True,
                rar5=version == 5,
                program=self._unrar_program,
                usage=self._usage,
            )
        except BaseException:
            cleanup()
            raise
        # Each member is held to its CRC32 by the run and verified on its own,
        # so the exit code adds nothing: the members are plaintext, or the password was
        # proved before the run (``_batch_password``).
        owned = _UnrarOwnedStream(stdout, proc, has_verifiable_hash=True)
        return _CheckedRun(owned, batch), cleanup

    def _iter_nonsolid_with_batches(
        self, copies: FileCopyPass
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        """The pass over a nonsolid archive, with batched ``unrar`` runs.

        The default pass yields every member and serves it as ``open()`` does. A
        member in a batch (:meth:`_nonsolid_pass_batches`) is served from its
        batch's output instead, demultiplexed by size as a solid pass is, unless
        its batch's output stopped lining up before it (:class:`_CheckedRun`): then
        it, and the rest of that batch, are read on their own.

        A batch's run starts when one of its members is opened, and ends when a
        member of a later batch is: a batch whose members are all skipped costs
        nothing. Within a batch, opening a member decodes the ones before it.
        """
        batches = self._nonsolid_pass_batches()
        if not batches:
            yield from super()._iter_with_data(copies)
            return
        slots: dict[int, tuple[_NonsolidBatch, int, int, _DictionaryCost]] = {}
        for batch in batches:
            offset = 0
            for position, index in enumerate(batch.indices):
                member = self._members[index]
                slots[id(member)] = (
                    batch,
                    position,
                    offset,
                    self._dictionary_costs[id(member)],
                )
                offset += batch.sizes[position]
        # The batch whose run is open, its block, and the run's cleanup.
        current: tuple[_NonsolidBatch, SolidBlockReader, Callable[[], None]] | None
        current = None

        def end_run() -> None:
            nonlocal current
            if current is None:
                return
            _, block, cleanup = current
            current = None
            try:
                block.close()
            finally:
                cleanup()

        def block_for(batch: _NonsolidBatch, member: ArchiveMember) -> SolidBlockReader:
            nonlocal current
            if current is not None and current[0] is batch:
                return current[1]
            end_run()
            password = (
                None if batch.key is None else self._batch_password(batch, member)
            )
            run, cleanup = self._nonsolid_batch_run(batch, password)
            try:
                tracked = self._track_decompressed(run)
                with _close_on_error(tracked):
                    block = SolidBlockReader(tracked)
            except BaseException:
                try:
                    run.close()
                finally:
                    cleanup()
                raise
            current = (batch, block, cleanup)
            return block

        def batched_open(member: ArchiveMember) -> MemberStreamParts:
            batch, position, offset, cost = slots[id(member)]
            if batch.tainted is None:
                # Every member of the batch fits the limit (the plan leaves out
                # those that do not), so this run never needs more than that.
                self._check_dictionary_memory(member, cost)
                block = block_for(batch, member)
                view: BinaryIO | None = None
                if batch.tainted is None:
                    # Positioning passes the members before it through their
                    # checks, so it is trusted only if the batch is still clean.
                    try:
                        view = block.open_member(offset, batch.sizes[position])
                    except EOFError:
                        view = None  # the run ended early: tainted
                if view is not None:
                    if batch.tainted is None:
                        with _close_on_error(view):
                            # No unverified-read report: a plaintext member has
                            # nothing to report, and an encrypted batch runs only
                            # with a password proved for its salt
                            # (``_batch_password``).
                            return self._payload_parts(view, member, track_output=False)
                    view.close()
            return self._open_member(member)

        # The base pass asks ``_pass_member_stream`` for each member's stream; a
        # member in a batch gets one served from its batch's run.
        self._pass_batched = (slots, batched_open)
        try:
            yield from super()._iter_with_data(copies)
        finally:
            self._pass_batched = None
            end_run()

    @override
    def _pass_member_stream(
        self,
        member: ArchiveMember,
        open_member: Callable[[ArchiveMember], MemberStreamParts] | None = None,
    ) -> ArchiveStreamImpl:
        """A member in a batch of the nonsolid pass (:meth:`_iter_nonsolid_with_batches`)
        is served from its batch's run, opened on the first read; any other as the base
        pass serves it."""
        batched = self._pass_batched
        if batched is not None and id(member) in batched[0]:
            return self._lazy_member_stream(member, batched[1], register=False)
        return super()._pass_member_stream(member, open_member)

    def _whole_copy_fits(self) -> bool:
        """Whether the copy of the whole stream source for ``unrar`` fits the spool
        limit beside the copies already charged; ``False`` when its size is not
        known and there is a limit."""
        size = self._spool.copy_size()
        if size is None:
            return self._config.spool_limits.max_bytes is None
        with self._spool.lock:
            return self._spool.budget(None).would_fit(size)

    def _solid_pass_groups(self) -> list[_PassRun] | None:
        """The solid streams of a pass over a stream source, each with the archive
        indices of its members with packed data (:func:`has_packed_data`), in order.

        ``None`` reads the original archive through one pipe: a source on disk,
        which needs no copy, and the shapes whose pipe stops early (a member of an
        unknown compression version, data out of reach) or that a synthetic header
        cannot hold (a RAR 1.5-4 member past 4 GiB), copied whole for a stream
        source. ``unrar`` prints the payload members of the streams in the order
        the original archive's pipe does, so the demultiplexing offsets do not
        change. A group that is empty is left out.
        """
        if self._spool.paths:
            return None
        groups, blocked_through = self._solid_stream_groups()
        return groups if blocked_through < 0 and groups else None

    def _solid_stream_groups(self) -> tuple[list[_PassRun], int]:
        """Every solid stream as :meth:`_solid_pass_groups` describes one, whatever
        the source, and the last archive index a synthetic archive cannot hold or
        ``unrar`` would stop at (-1 when there is none). The groups that start
        after that index are whole; the others are not to be used."""
        members = self._archive.members
        starts = solid_run_starts(info for info in members if info.found is None)
        groups: list[_PassRun] = []
        blocked_through = -1
        stream_start = -1
        group_start = -2
        for index, info in enumerate(members):
            if info.found is not None:
                # Salvage found it past damage: the pass reads it on its own
                # (``_plan``), so the groups are the default walk's.
                continue
            if id(info) in starts or stream_start < 0:
                stream_start = index
            if (
                info.unknown_compression_version() is not None
                or id(info) in self._solid_after_undecodable
            ):
                blocked_through = index
                continue
            if not has_packed_data(info):
                continue
            if not _data_is_reachable(info) or (
                self._archive.version != 5 and info.compress_size >= 1 << 32
            ):
                blocked_through = index
                continue
            if group_start != stream_start:
                groups.append(_PassRun(stream_start, [], 0))
                group_start = stream_start
            groups[-1].indices.append(index)
            groups[-1].packed += info.compress_size
        return groups, blocked_through

    def _rest_outputs(self) -> _RestOutputs:
        """The plan of the outputs a solid pass reads after a member failed its
        check, none started yet."""
        groups, blocked_through = self._solid_stream_groups()
        return _RestOutputs(
            groups,
            [group.start for group in groups],
            {id(info): index for index, info in enumerate(self._archive.members)},
            blocked_through,
        )

    def _rest_run(
        self, groups: list[_PassRun], position: int, sound: int
    ) -> tuple[_PassRun, int]:
        """The run of a :class:`_RestOutputs` that starts at ``groups[position]``,
        and the position after it.

        It takes the next stream while its packed bytes stay within ``sound``, the
        packed bytes of the runs read without a failure since the last one, and
        within :func:`_pass_run_bytes`. So the first run after a failure is one
        stream, and each sound run lets the next be as large as all the runs
        before it together: a failure in a run of several streams makes the pass
        copy again less than ``sound`` bytes, and many small sound streams still
        share an ``unrar`` start. ``groups`` is left as it is.
        """
        limit = min(sound, _pass_run_bytes(self._config.spool_limits))
        first = groups[position]
        run = _PassRun(first.start, list(first.indices), first.packed)
        position += 1
        while position < len(groups) and run.packed + groups[position].packed <= limit:
            run.indices.extend(groups[position].indices)
            run.packed += groups[position].packed
            position += 1
        return run, position

    def _pass_entries(
        self, indices: Iterable[int], *, first: int = 0, name: str | None = None
    ) -> Iterator[SyntheticMember]:
        """The synthetic members for archive ``indices``, the first at position
        ``first``, each made when the writer takes it: its header is read again and
        checked then, right before its data is copied. The source is then read
        forward once. Reading every header first makes a remote source fetch the data
        between them ahead, and then fetch it again for the copy. ``name`` is the
        member an error names, by default the one whose header it is. A header that
        cannot be written raises :class:`SyntheticUnsupported`, which the passes rule
        out before they start."""
        members = self._archive.members
        for position, index in enumerate(indices, first):
            entry = self._synthetic_entry(
                self._members[index].name if name is None else name,
                members[index],
                position,
            )
            if entry is None:
                raise SyntheticUnsupported("a synthetic header that cannot be written")
            yield entry

    def _found_pass_plan(self) -> _FoundPass | None:
        """The second pipe of a solid pass, for members salvage found past damage,
        or ``None`` when no found member can come from one.

        A found member's own read decodes its solid stream, through a synthetic
        archive of it, back to the member that restarts the decoder; in a pass,
        one ``unrar`` per member decoded each stream once for each member in it.
        Here each found stream is decoded once: runs of whole streams, as for a
        stream source (:meth:`_solid_pass_runs`). A stream qualifies when it starts
        at a found member a run may start at (:func:`solid_run_starts`), and every
        member in it is one the run can carry and its own read would decode: known
        size, data in reach, a known compression version, no lost bytes in its chain.
        A stream that does not qualify is read member by member, as ``open()`` reads it.
        """
        if self._unar_policy is not None:
            return None
        members = self._archive.members
        listed = self._members
        starts = solid_run_starts(members)
        streams: list[list[int]] = []
        current: list[int] | None = None
        for index, info in enumerate(members):
            if info.found is None:
                current = None
                continue
            if id(info) in starts:
                current = []
                streams.append(current)
            elif current is None:
                # Continues a stream that did not start at a found member.
                continue
            current.append(index)
        cap = _pass_run_bytes(self._config.spool_limits)
        runs: list[_PassRun] = []
        offsets: dict[int, int] = {}
        costs: dict[int, _DictionaryCost] = {}
        cursor = 0
        peak = _NO_DICTIONARY
        for stream in streams:
            if not all(self._found_pass_carries(index) for index in stream):
                continue
            packed = [i for i in stream if has_packed_data(members[i])]
            if not packed:
                continue
            size = sum(members[i].compress_size for i in packed)
            if runs and runs[-1].packed + size <= cap:
                runs[-1].indices.extend(packed)
                runs[-1].packed += size
            else:
                runs.append(_PassRun(stream[0], packed, size))
            for index in stream:
                info, member = members[index], listed[index]
                peak = _larger_cost(peak, self._dictionary_costs[id(member)])
                if info.is_payload_file() and member.is_file:
                    assert member.size is not None
                    room, sliced = self._output_room(member, info, member.size)
                    if sliced:
                        offsets[id(info)] = cursor
                        costs[id(member)] = peak
                    cursor += room
        if not runs:
            return None
        return _FoundPass(runs, offsets, costs)

    def _found_pass_carries(self, index: int) -> bool:
        """Whether a run of the found pass can carry member ``index``, as
        :meth:`_found_pass_plan` asks."""
        info = self._archive.members[index]
        member = self._members[index]
        if info.is_file_copy() or info.encryption_unknown:
            return False
        if info.unknown_compression_version() is not None:
            return False
        if id(info) in self._solid_after_undecodable:
            return False
        if not _data_is_reachable(info):
            return False
        if self._archive.version != 5 and info.compress_size >= 1 << 32:
            return False
        if info.is_payload_file() and member.is_file and member.size is None:
            return False
        return (
            self._lost_chain_error(member, info) is None
            and self._missing_data_error(member, info) is None
            and self._cut_data_error(member, info) is None
        )

    def _solid_pass_run_plan(self, groups: list[_PassRun]) -> list[_PassRun] | None:
        """The runs of solid streams a pass over a stream source reads one at a time
        when it is not fed rolling volumes. ``groups`` is left as it is.

        Each run is whole solid streams (``groups``, :meth:`_solid_pass_groups`). A
        run takes the next stream while its packed bytes stay within
        :func:`_pass_run_bytes`, so an archive of many small streams does not start
        one ``unrar`` per stream; a larger stream runs alone.

        ``None`` reads the original archive through one pipe, copied whole: an
        archive that would be one run. That run would hold every packed member, so
        it saves no disk over the whole-archive copy, and it reads each header
        again: measured on 4,000 members of 250 B from a ``BytesIO``, 502 ms
        against 414 ms for the whole copy.
        """
        runs = self._pack_runs(groups)
        return runs if len(runs) > 1 else None

    def _pack_runs(self, groups: list[_PassRun]) -> list[_PassRun]:
        """``groups`` joined into runs of at most :func:`_pass_run_bytes` packed
        bytes each; a larger stream runs alone. ``groups`` is left as it is."""
        cap = _pass_run_bytes(self._config.spool_limits)
        runs: list[_PassRun] = []
        for group in groups:
            if runs and runs[-1].packed + group.packed <= cap:
                runs[-1].indices.extend(group.indices)
                runs[-1].packed += group.packed
            else:
                runs.append(_PassRun(group.start, list(group.indices), group.packed))
        return runs

    def _runs_block(self, runs: list[_PassRun]) -> SolidBlockReader:
        """The output of ``runs`` read back to back, to be cut by offset: the second
        pipe of a solid pass (the members salvage found, or the streams left after
        a member failed its check)."""
        owned = _SolidPassPipe(
            self._solid_pass_runs(runs, self._archive_data_password())
        )
        with _close_on_error(owned):
            tracked = self._track_decompressed(owned)
        with _close_on_error(tracked):
            return SolidBlockReader(tracked)

    def _solid_pass_runs(
        self, runs: list[_PassRun], password: str | None
    ) -> Callable[[], tuple[BinaryIO, Callable[[], None]] | None]:
        """Start ``unrar`` on the next run's synthetic archive, or ``None`` after
        the last: the output stream and the cleanup that removes the file."""
        pending = iter(runs)
        members = self._archive.members
        version = self._archive.version

        def next_run() -> tuple[BinaryIO, Callable[[], None]] | None:
            run = next(pending, None)
            if run is None:
                return None
            indices = run.indices
            name = self._members[indices[0]].name
            charge = SyntheticArchive.overhead(version) + sum(
                member_size_bound(members[index], position)
                for position, index in enumerate(indices)
            )
            with self._spool.lock:
                self._synthetics.reserve(
                    charge,
                    name,
                    "the packed bytes of one run of solid streams",
                    fallback=False,
                )
            synthetic: SyntheticArchive | None = None

            def cleanup() -> None:
                if synthetic is not None:
                    synthetic.close()
                with self._spool.lock:
                    self._spool.budget(None).release(charge)

            # The file is made inside the ``try``: a temporary file that cannot be
            # made must give the charge back too.
            try:
                synthetic = SyntheticArchive(version, solid=True)
                synthetic.append(self._pass_entries(indices))
                proc, stdout = open_unrar_p(
                    synthetic.path,
                    password=password,
                    version_control=True,
                    rar5=version == 5,
                    program=self._unrar_program,
                    usage=self._usage,
                )
            except BaseException:
                cleanup()
                raise
            # As for the original archive's pipe (below): every member is verified
            # on its own, so only a wrong password's exit maps.
            owned = _UnrarOwnedStream(
                stdout,
                proc,
                has_verifiable_hash=True,
                password_in_doubt=self._any_password_in_doubt,
                holds_undecryptable=self._any_encryption_damaged,
            )
            return owned, cleanup

        return next_run

    def _drive_solid_pass(
        self,
        copies: FileCopyPass,
        spawn: Callable[[], BinaryIO],
        plan: Callable[
            [ArchiveMember, RarMemberInfo, int | None, bool],
            int | Callable[[], BinaryIO] | None,
        ],
        *,
        costs: dict[int, _DictionaryCost] | None = None,
        on_pipe: Callable[[Callable[[], SolidBlockReader]], None] | None = None,
        wrap_member: Callable[[ArchiveMember, BinaryIO], BinaryIO] | None = None,
        on_member_error: Callable[[ArchiveMember, ArchiveyError], None] | None = None,
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        """The solid pass over one process's output, demultiplexed by offset.

        ``costs`` replaces :meth:`_pass_dictionary_costs` when the output comes
        from one process per run of solid streams (:class:`_SolidPassPipe`), and
        is read only when a member's stream is made, so a pass that lists as it
        goes can fill it in as each member is listed. ``on_pipe`` is given the
        function that starts the process (or returns the running one's output), for
        a pass whose listing has to read that output itself
        (``rar.forward_reader``). Such a pass may start the process to list, so
        the ``_pipe`` promise below holds only for a pass without ``on_pipe``.

        ``wrap_member`` wraps the slice of a member placed by offset, before the
        password watch and outer verifier, for checks on the source as it is read.
        ``on_member_error`` is given each error the stream of a member placed by
        offset raises, the verifier's included, and each error of a member ``plan``
        placed in another output (:class:`_OtherOutput`).

        ``spawn`` starts the process and returns its output stream. ``plan`` gets each
        payload member, its stream size and whether its read checks a digest, and
        returns the member's offset in that output, an ``open_fn`` that serves it
        some other way, or ``None`` to serve it exactly as ``open()`` does: a member
        the output does not hold, or one it holds but the pass may not read from
        there (no digest to check it by). A plain ``int | Callable | None`` is enough
        for that answer; no slot type is needed.

        ``plan`` may keep a running cursor (the ``unrar`` pass does). This driver
        calls it once for every payload member that gets past the earlier branches,
        in listing order. It never calls it for a file copy, a non-payload member,
        or a member that runs into a missing volume (only the last member present
        can, so skipping it shifts no later offset). The rule a cursor-keeping
        ``plan`` must keep is that it advances the cursor past every member the
        output carries, whatever it answers, and never for one the output does not
        carry; either mistake would shift every later offset.
        """
        solid: SolidBlockReader | None = None
        sources = self._file_copy_sources(copies)
        pass_costs = self._pass_dictionary_costs() if costs is None else costs

        def _pipe() -> SolidBlockReader:
            """Spawn the process on the first read into the pass, not at pass start.

            A caller that iterates the pass without reading any member — listing a
            solid RAR through ``stream_members``, or an extraction whose selector
            matches nothing — never spawns a process and is never asked for a
            password, unless the pass was given ``on_pipe``: a pass that reads its
            source forward starts the process when its listing needs a volume
            ``unrar`` has to finish first. The stream-source copy lives here too, so
            that caller also writes nothing.
            """
            nonlocal solid
            if solid is None:
                owned = spawn()
                with _close_on_error(owned):
                    tracked = self._track_decompressed(owned)
                with _close_on_error(tracked):
                    solid = SolidBlockReader(
                        tracked if sources is None else sources.tee(tracked)
                    )
            return solid

        if on_pipe is not None:
            on_pipe(_pipe)

        def _open(member: ArchiveMember) -> ArchiveStreamImpl | None:
            # Read straight from the archive (RAR3/4 stores the target as plain
            # member data), not through the pipe, so its offsets do not move.
            self._read_pass_link_target(member)
            raw = member._raw
            assert isinstance(raw, RarMemberInfo)
            if sources is not None:
                # The driver has closed the previous member's stream: a source whose
                # last copy that was is read by nothing now.
                sources.advance()
            if raw.is_file_copy():
                if (
                    sources is not None
                    and member.link_target_member is not None
                    and copies.yields(member)
                ):
                    # Only the copies counted up front count down.
                    sources.copy_reached(id(member.link_target_member))
                # Not in the pipe; served from its source's bytes, kept as the pipe
                # passed them, so the solid stream is not decoded again for it.
                return self._pass_file_copy_stream(
                    member,
                    sources,
                    lambda end: _pipe().open_member(end, 0),
                    pass_costs,
                )
            if member.type is MemberType.DIRECTORY:
                # ``unrar p`` writes nothing for a directory, so declared directory
                # data is not in the pipe and takes no offset in it. It is served
                # as ``open()`` serves it: sliced from the archive when stored and
                # unencrypted, refused on the first read otherwise.
                return (
                    self._lazy_member_stream(member, register=False)
                    if pass_has_data(member)
                    else None
                )
            if not raw.is_payload_file() or not member.is_file:
                return None
            size = member.size
            slot = self._solid_pass_slot(
                member, raw, plan, size, self._read_checks_digest(member, raw)
            )
            if slot is None:
                return self._lazy_member_stream(member, register=False)
            open_fn: Callable[[], BinaryIO]
            if isinstance(slot, int):
                # A ``plan`` places no member of unknown size: the output is split
                # by size.
                assert size is not None
                offset = slot
                if sources is not None and sources.is_source(id(member)):
                    sources.register(id(member), offset, size)
                cost = pass_costs[id(member)]

                def open_fn() -> BinaryIO:
                    # Checked on the first read, as the spawn is: a pass that skips
                    # this member is not refused for it. Verify is fused into the
                    # outer ArchiveStream, so a never-opened handle skips verify on
                    # close (no solid positioning, and no process, for unread members).
                    self._check_dictionary_memory(member, cost)
                    stream = _pipe().open_member(offset, size, lazy=True)
                    if wrap_member is not None:
                        stream = wrap_member(member, stream)
                    return self._watch_unverified(stream, member)

            else:
                open_fn = slot

            def open_checked() -> MemberStreamParts:
                # The digest checks are made after ``open_fn``, which starts the
                # process and so settles the password: a provider is not asked before
                # that, and a tweaked digest then has no key.
                stream = open_fn()
                with _close_on_error(stream):
                    return self._payload_parts(stream, member, track_output=False)

            on_error = (
                (lambda exc: on_member_error(member, exc))
                if on_member_error is not None and isinstance(slot, (int, _OtherOutput))
                else None
            )
            # Not registered, as the base class's pass streams are not: the pass holds
            # the live-stream slot for all of them (``_iter_stream_members``).
            return self._wrap_member_stream(
                member.name,
                open_checked,
                size=member.size,
                track_output=False,
                seekable=False,
                on_error=on_error,
            )

        def _cleanup() -> None:
            try:
                if solid is not None:
                    solid.close()
            finally:
                if sources is not None:
                    sources.close()

        yield from self._drive_pass_streams(
            self._listed_members(),
            open_member=_open,
            cleanup=_cleanup,
        )

    def _solid_pass_slot(
        self,
        member: ArchiveMember,
        raw: RarMemberInfo,
        plan: Callable[
            [ArchiveMember, RarMemberInfo, int | None, bool],
            int | Callable[[], BinaryIO] | None,
        ],
        size: int | None,
        has_hash: bool,
    ) -> int | Callable[[], BinaryIO] | None:
        """Where a payload member of a solid pass is served from.

        The member's offset in the program's output, an ``open_fn`` that serves it
        some other way (a refusal for missing or cut data), or ``None`` to serve it
        as ``open()`` does. ``plan`` is :meth:`_drive_solid_pass`'s.
        """
        if self._missing_data_error(member, raw) is not None:
            # Every member from the first missing volume on is refused here,
            # and the output ends at that volume, so leaving them out of
            # ``plan`` shifts no offset a member before it is read at.
            def _refused() -> BinaryIO:
                error = self._missing_data_error(member, raw)
                assert error is not None
                raise error

            return _refused
        planned = plan(member, raw, size, has_hash)
        if planned is None:
            return None
        # The pass has no native-decrypt or unsettled-plaintext branch: every
        # member it does not slice directly and ``plan`` does not hand back
        # to ``open()`` (by answering ``None``) is served from the program's output, stored
        # encrypted ones included. So for the members that reach here this
        # one test is the whole of "a member a program would decode".
        # ``plan`` still runs for a refused member, so the offsets of any member
        # listed after it do not move.
        if raw.encryption_damaged:

            def _undecryptable() -> BinaryIO:
                raise self._encryption_damaged_error(member)

            return _undecryptable
        if (
            not self._can_direct_read(raw)
            and self._cut_data_error(member, raw) is not None
        ):

            def _cut() -> BinaryIO:
                error = self._cut_data_error(member, raw)
                assert error is not None
                raise error

            return _cut
        return planned

    @override
    def _translate_exception(self, exc: Exception) -> ArchiveyError | None:
        if isinstance(exc, EOFError):
            return TruncatedError("RAR solid stream ended before the requested member")
        return None

    def _read_checks_digest(self, member: ArchiveMember, raw: RarMemberInfo) -> bool:
        """Whether a read of ``member`` checks a stored digest.

        Answered without the password, which a provider may not have been asked for
        yet: a tweaked digest counts when there is a password to ask for, since the
        read either gets one and checks the digest, or raises.
        """
        return bool(member.hashes) or (
            _crc_is_tweaked(raw)
            and (raw.crc32 is not None or raw.blake2sp_hash is not None)
            and self._passwords.candidates.has_passwords()
        )

    def _digest_password(self, member: ArchiveMember, raw: RarMemberInfo) -> str | None:
        """The password that keys ``member``'s tweaked digest: the one its data is
        decoded with, since the HashKey of any other fails good data.

        Ask it once the read has settled that password: the answer is then the one
        remembered, with no new prompt or probe. ``None`` when the caller gave no
        password. A member whose PswCheck accepts no candidate raises
        ``EncryptionError``, as ``open()`` does.
        """
        if not self._passwords.candidates.has_passwords():
            return None
        if self._decrypts_natively(raw):
            return self._stored_data_password(member, raw)
        return self._member_data_password(member)

    def _tweaked_verify_spec(
        self, member: ArchiveMember, info: RarMemberInfo
    ) -> (
        tuple[
            dict[HashAlgorithm, bytes],
            dict[HashAlgorithm, Callable[[bytes], bytes]],
        ]
        | None
    ):
        """Build ``(expected, digest_transforms)`` for tweaked RAR5 checksums.

        Returns ``None`` when checksums are not tweaked or no password is available
        (:meth:`_digest_password`); see :meth:`_tweaked_verify_spec_for`.
        """
        if not _crc_is_tweaked(info):
            return None
        password = self._digest_password(member, info)
        if password is None:
            return None
        return self._tweaked_verify_spec_for(info, password)

    def _tweaked_verify_spec_for(
        self, info: RarMemberInfo, password: str
    ) -> (
        tuple[
            dict[HashAlgorithm, bytes],
            dict[HashAlgorithm, Callable[[bytes], bytes]],
        ]
        | None
    ):
        """:meth:`_tweaked_verify_spec` of a member whose data ``password`` decodes.

        Expected values are the *stored* (already tweaked) digests; transforms apply
        ``ConvertHashToMAC`` to the plaintext digest before compare.
        """
        enc = info.file_encryption
        if enc is None:
            return None
        hash_key = rar5_hash_key(
            password, enc.salt, enc.kdf_count, kdf_cache=self._passwords.kdf_cache
        )
        expected: dict[HashAlgorithm, bytes] = {}
        transforms: dict[HashAlgorithm, Callable[[bytes], bytes]] = {}
        if info.crc32 is not None:
            expected[HashAlgorithm.CRC32] = crc32_digest(info.crc32)
            transforms[HashAlgorithm.CRC32] = lambda digest, hk=hash_key: crc32_digest(
                convert_crc_to_mac(int.from_bytes(digest, "big"), hk)
            )
        if info.blake2sp_hash is not None:
            expected[HashAlgorithm.BLAKE2SP] = info.blake2sp_hash
            transforms[HashAlgorithm.BLAKE2SP] = lambda digest, hk=hash_key: (
                convert_blake2sp_to_mac(digest, hk)
            )
        if not expected:
            return None
        return expected, transforms

    @override
    def _reports_member_read(self, member: ArchiveMember) -> bool:
        raw = member._raw
        if not isinstance(raw, RarMemberInfo):
            return False
        if raw.header_damaged or _unchecked_after_damage(raw):
            return True
        source = _copy_source(member)
        return source is not None and self._reports_member_read(source)

    @override
    def _report_member_read(self, member: ArchiveMember) -> None:
        """``MEMBER_HEADER_DAMAGED`` for a member listed from a header that failed its
        CRC (``RarMemberInfo.damaged_header``), on each read and never at listing.

        In a solid archive, a member with no digest after such a header has nothing
        to check its bytes: after a skipped SERVICE header with data the solid state
        is known to be wrong, so the read raises :class:`CorruptionError` (a refusal
        ranks above wrong data, DR-1); after a listed member, only the split rests on
        that member's size, which its own CRC checks, so the read goes on with
        ``DIGEST_UNVERIFIABLE``.
        """
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        source = _copy_source(member)
        if source is not None and self._reports_member_read(source):
            # A file copy reads its source's bytes (_open_file_copy).
            self._report_member_read(source)
        if _unchecked_after_damage(raw):
            report_unchecked_after_damage(
                self._diagnostics_collector, self._archive_name, member, raw
            )
        if raw.damaged_header is None:
            return
        volume, offset = raw.damaged_header
        in_set = self._in_set
        where = f" of volume {volume + 1}" if in_set else ""
        self._diagnostics_collector.emit(
            code=DiagnosticCode.MEMBER_HEADER_DAMAGED,
            message=(
                f"RAR member {quoted(member.name)} is listed from a header that "
                f"failed its CRC (at byte {offset}{where}), as unrar lists "
                "it; its data is still checked against its own digest, but its name, "
                "type, mode, times and flags may be wrong."
            ),
            context=MemberHeaderDamageContext(
                archive_name=self._archive_name,
                member_name=member.name,
                member_id=member.member_id,
                format=ArchiveFormat.RAR.display_name,
                volume_index=volume if in_set else None,
                header_offset=offset,
            ),
            member=member,
            logger=integrity_logger,
        )

    def _payload_verify_args(
        self, member: ArchiveMember
    ) -> tuple[
        Mapping[HashAlgorithm, bytes] | None,
        int | None,
        Mapping[HashAlgorithm, Callable[[bytes], bytes]] | None,
        ArchiveMember | None,
    ]:
        """Return ``(hashes, size, transforms, member)`` for fused verify, or Nones.

        Verify every member's declared length (and any CRC32/BLAKE2sp) as it is
        read. Tweaked RAR5 digests (HASHMAC) use ConvertHashToMAC transforms when
        a password is available.
        """
        expected: Mapping[HashAlgorithm, bytes] = member.hashes
        transforms: Mapping[HashAlgorithm, Callable[[bytes], bytes]] | None = None
        raw = member._raw
        if isinstance(raw, RarMemberInfo):
            tweaked = self._tweaked_verify_spec(member, raw)
            if tweaked is not None:
                expected, transforms = tweaked
        if member.size is None and not expected and not member._size_unread:
            return None, None, None, None
        return expected, member.size, transforms, member

    def _payload_parts(
        self,
        inner: BinaryIO,
        member: ArchiveMember,
        *,
        track_output: bool = True,
        rewind_warning: RewindWarning | None = None,
    ) -> MemberStreamParts:
        hashes, size, transforms, verify_member = self._payload_verify_args(member)
        return self._member_parts(
            inner,
            member.name,
            size=member.size,
            track_output=track_output,
            expected_hashes=hashes,
            expected_size=size,
            digest_transforms=transforms,
            verify_member=verify_member,
            # A member of unknown size (``_size_left_unknown``) takes its size from
            # this read once it is verified.
            fill_size=size is None,
            rewind_warning=rewind_warning,
            digest_error=self._content_error(member),
        )

    def _is_directly_sliceable(self, info: RarMemberInfo) -> bool:
        """Everything the direct read needs except an answer about encryption.

        Split out so ``_open_member`` can tell a member that genuinely needs
        ``unrar`` from one whose bytes are sitting right there and are held back
        only because the header never settled whether they are ciphertext.
        """
        # The member's own solid flag does not matter here: a stored member's bytes
        # are plaintext where they sit, even inside a solid stream (``rar -s -ms``),
        # and its parts, when split across volumes, are joined in order.
        return info.is_stored and _data_is_reachable(info)

    def _stored_sizes_error(
        self, member: ArchiveMember, info: RarMemberInfo
    ) -> CorruptionError | None:
        """The refusal of a member read by :meth:`_can_direct_read` whose two sizes
        differ, or ``None``.

        A plaintext stored member packs exactly its own bytes; only encryption
        (padding to the AES block) makes the two sizes differ, and encrypted members
        are not read this way. ``unrar`` writes the smaller of the two sizes, the
        size check trusts the unpacked one, and neither is the member.
        """
        if info.compress_size == info.file_size:
            return None
        return CorruptionError(
            f"This stored RAR member declares {info.file_size} bytes but packs "
            f"{info.compress_size}; a stored member's two sizes must match.",
            archive_name=self._archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )

    def _can_direct_read(self, info: RarMemberInfo) -> bool:
        # ``encryption_unknown`` is excluded here rather than refused: slicing the
        # stored bytes and handing them straight back would present ciphertext as
        # plaintext if the unread record was the encryption record, so that member
        # goes through ``_confirm_unsettled_plaintext`` first (see ``_open_member``).
        return (
            self._is_directly_sliceable(info)
            and not info.is_encrypted
            and not info.encryption_unknown
        )

    def _confirm_unsettled_plaintext(
        self, info: RarMemberInfo, member: ArchiveMember
    ) -> None:
        """Prove a cut-short member's stored bytes are plaintext, or raise.

        The member's header stopped before its extra records were read to the end,
        so nothing in it says whether the data is encrypted — and routing to
        ``unrar`` would not settle it either. Measured on unrar 7.00, it reads the
        same damaged header and reaches the same wrong conclusion (``unrar l`` drops
        the encrypted marker); what it actually does is refuse when a digest that
        survived the damage fails against the bytes, and hand them back unverified
        when none survived. Archivey applies the same digest test and refuses the
        second case (``dev-docs/formats/rar.md``, extra record rule 7).

        Which digest survives is the writer's choice, not ours: RAR5 keeps CRC32 in
        the fixed FILE header and BLAKE2sp in the extra area, so a cut area destroys
        one and leaves the other. A surviving digest is a real discriminator because
        an encrypted member's stored digests are key-tweaked (``ConvertHashToMAC``)
        whenever the writer sets that flag, and are the *plaintext* digest when it
        does not — ciphertext matches neither.

        The check runs **before** any byte is handed back, like the ZIP ZipCrypto
        stored path (``_open_stored_confirmed``): both face a member whose framing
        cannot reject wrong bytes incrementally, and a caller that stops reading
        early would otherwise never reach the end-of-stream verdict. The extra pass
        costs one read of an already-damaged member and never touches the happy path.
        """
        hashes, size, transforms, _ = self._payload_verify_args(member)
        # ``member=`` is deliberately omitted: this is a confirmation pass, and any
        # diagnostic it emitted would be attached to the member a second time by the
        # real read that follows.
        verifier = (
            build_member_verifier(
                hashes,
                expected_size=size,
                collector=self._diagnostics_collector,
                archive_name=self._archive_name,
                digest_transforms=transforms,
            )
            if hashes
            else None
        )
        # Two ways to have nothing to go on, and they end the same: the cut took the
        # only digest with it, or the one it left is an algorithm this installation
        # cannot compute. The second matters because such a verifier is dropped
        # silently and would then confirm the member by finding no fault at all.
        if verifier is None or not verifier.expected_algorithms:
            raise CorruptionError(
                "This RAR5 member's header stopped before its extra records were "
                "read to the end, so whether the member is encrypted is unknown, "
                "and no usable checksum survived the damage to tell its stored "
                "bytes from ciphertext. Reading it would risk returning encrypted "
                "bytes as file content.",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        view = self._direct_view(info)
        try:
            while verifier.read(view, _CONFIRM_CHUNK_BYTES):
                pass
        # TruncatedError is a CorruptionError subclass: this clause must stay first.
        except TruncatedError as exc:
            # A member whose bytes end short of its declared size is a truncated
            # member, whatever its header said, and relabelling that as a verdict
            # about encryption would name a cause that did not happen. This pass
            # is interpreting one outcome — the digest — and has nothing to add
            # to the others, so they travel as they would on an ordinary read.
            #
            # Stamped because this pass raises from the open path rather than from
            # a member read, which is where the reader's own boundary would have
            # filled these in: without it the same truncation named the archive
            # and the member on an intact header and named neither on a cut-short
            # one.
            self._stamp_error_context(exc, member.name)
            raise
        except CorruptionError as exc:
            # What is left is the digest verdict. The verifier's other
            # ``CorruptionError`` is an over-run, which cannot happen here: the
            # view is bounded to the member's declared size, so the probe past
            # the end reads ``b""`` however much archive follows.
            raise CorruptionError(
                "This RAR5 member's header stopped before its extra records were "
                "read to the end, so whether the member is encrypted is unknown, "
                "and its stored bytes do not match the checksum that survived the "
                "damage: they are either encrypted or corrupt.",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            ) from exc
        finally:
            view.close()

    def _direct_view(self, info: RarMemberInfo, length: int | None = None) -> BinaryIO:
        # Never past the packed span: whatever the unpacked size claims, the bytes
        # after ``compress_size`` belong to the next header, not to this member.
        # ``_open_member`` refuses a plaintext stored member whose two sizes differ
        # before it gets here. The clamp covers the caller that check does not reach,
        # the unsettled-plaintext path (``_confirm_unsettled_plaintext`` and the read
        # after it): there a member declaring more than it packs ends short, and the
        # size check reports it as truncated.
        size = min(info.file_size, info.compress_size) if length is None else length
        if not info.data_parts:
            return self._shared.view(info.data_offset, size)
        # A member split across volumes: its parts, in order, then cut to ``size``.
        views: list[BinaryIO] = []
        remaining = size
        for offset, part_size in info.data_parts:
            if remaining <= 0:
                break
            take = min(part_size, remaining)
            views.append(self._shared.view(offset, take))
            remaining -= take
        if not views:
            return self._shared.view(info.data_offset, 0)
        return JoinedViews(views)

    @override
    def _ensure_link_target(self, member: ArchiveMember) -> None:
        """Fill in a symlink's target when listing could not.

        A RAR5 link carries its target in the header's redirect record. A RAR 1.5-4
        link stores it as the member's data: read here when stored, decrypted here
        when stored and encrypted, and otherwise reported as unavailable.
        """
        if member.type != MemberType.SYMLINK or member.link_target is not None:
            return
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        if raw.file_redir is not None:
            member.link_target = _rar5_redirect_target(raw.file_redir)
            return
        # RAR4: symlink target stored as M0 member data (even when file_solid).
        if (
            raw.is_stored
            and not raw.is_encrypted
            and not raw.encryption_unknown
            # Either size: a header where only one is zero is damage, refused below,
            # not an archive that recorded no target.
            and (raw.file_size > 0 or raw.compress_size > 0)
            and _data_is_reachable(raw)
        ):
            self._read_stored_link_target(member, raw)
            return
        if (
            raw.is_encrypted
            and self._natively_decryptable(raw)
            and self._crypto_usable()
        ):
            # Stored and encrypted: decrypted here as ``open()`` would, so with the
            # password the target lists as it does from a plain archive, and without
            # it the link is reported as locked (``password_required``), as in ZIP and
            # 7z. The read is capped like any data-stored target. A target with both
            # sizes zero passes ``_natively_decryptable``, decrypts to no bytes and is
            # reported by the shared empty-target check (``target_empty``), not by
            # the ``no_target_data`` reason of ``_report_unreachable_link_target``.
            self._link_target_from_data(
                member,
                lambda: self._member_stream(
                    self._open_encrypted_link_target(member, raw)
                ),
                reparse_fallback=None,
            )
            return
        self._report_unreachable_link_target(member, raw)

    def _read_stored_link_target(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> None:
        """Read a RAR 1.5-4 symlink target stored, unencrypted, as the member's data."""
        # As for the member read, neither a solid flag nor a split holds the
        # target back: a stored target needs no decoder, and split parts are
        # joined in order. ``encryption_unknown`` needs no reason in
        # ``_report_unreachable_link_target``: only the RAR5 extra-area walk sets
        # it, and a RAR5 symlink takes its target from ``file_redir`` instead.
        #
        # A stored target is its packed bytes, so the two sizes must agree, as
        # ``_open_member`` requires of any stored member. A header that declares
        # more would have the read take the next header, and whatever follows
        # it, as the target. This comes before the cap below, so a header whose
        # sizes disagree is reported as damage rather than as an oversized target
        # it does not hold.
        if raw.file_size != raw.compress_size:
            raise CorruptionError(
                "The stored symlink target's declared size "
                f"({raw.file_size} bytes) does not match its packed size "
                f"({raw.compress_size} bytes)",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        # Stored, so the read is the header's own size and cannot amplify; it is
        # still held to the cap every data-stored target is, and an oversized one
        # is refused before any of it is read.
        if raw.file_size > MAX_LINK_TARGET_BYTES:
            self._emit_link_target_too_long(member)
            return
        view = self._direct_view(raw, raw.file_size)
        try:
            data = view.read()
        finally:
            view.close()
        # The header's data CRC32 covers these bytes, and the header CRC does not,
        # so past the size check above this is the only check a damaged target
        # meets. Held to it as ZIP and 7z hold theirs: a mismatch raises, and the
        # listing, or a pass when it reaches the link, lists the link targetless
        # (`_report_unreadable_link_target`) while open/extract re-raise.
        # A short read is caught by the same comparison. Encrypted members never
        # reach here, so the CRC is never a RAR5 key-tweaked one.
        if raw.crc32 is not None and zlib.crc32(data) != raw.crc32:
            raise CorruptionError(
                "The stored symlink target does not match its CRC32 checksum",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        member.link_target = data.decode("utf-8", errors="surrogateescape")

    def _report_unreachable_link_target(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> None:
        """Report why a RAR 1.5-4 symlink's target is left unset."""
        # Encrypted / compressed target without usable direct bytes: leave unset. The
        # reason still has to reach the caller — `SYMLINK_TARGET_UNAVAILABLE` is in
        # `ARCHIVE_INTEGRITY_CODES`, so a strict policy refuses the archive, and a
        # lenient one gets a diagnostic instead of a link whose absence is unexplained.
        #
        # Only the last of these is the archive recording no target; the other three
        # are targets in the archive that this direct read cannot reach, which
        # extraction reports as a per-member failure (``target_in_archive``). The
        # encrypted one is a target archivey cannot decrypt itself (compressed, split,
        # RAR 2.0's cipher, or no ``cryptography``) rather than a missing password, so
        # it does not claim that a password would help.
        if raw.is_encrypted:
            reason = "target_data_encrypted"
            if self._natively_decryptable(raw):
                detail = "its data is encrypted and cryptography is not installed"
            else:
                detail = "its data is encrypted in a form archivey does not decrypt"
            in_archive = True
        elif not _data_is_reachable(raw):
            reason = "target_data_split_across_volumes"
            detail = "its data is split across volumes and not every part was found"
            in_archive = True
        elif not raw.is_stored:
            reason = "target_data_compressed"
            detail = "its data is compressed rather than stored"
            in_archive = True
        else:
            reason = "no_target_data"
            detail = "it carries no data"
            in_archive = False
        self._emit_link_target_unavailable(
            member,
            reason=reason,
            message=(
                f"Cannot read the symlink target of {quoted(member.name)} because {detail}; "
                f"leaving link_target unset."
            ),
            target_in_archive=in_archive,
        )

    def _member_for(self, info: RarMemberInfo) -> ArchiveMember:
        """The listed member whose parse record is ``info``."""
        by_raw = self._members_by_raw
        if by_raw is None:
            by_raw = self._members_by_raw = {id(m._raw): m for m in self._members}
        return by_raw[id(info)]

    def _measured_size(self, member: ArchiveMember) -> int | None:
        """``member.size``, read once on its own to fill it in when it is unknown.

        A pass splits one program's output by size (:meth:`_iter_with_data`), and
        a member of unknown size (:func:`_size_left_unknown`) has no length to skip
        its bytes by. Its own run, the one ``open()`` uses, decodes it, and the
        verified read fills ``size`` (``fill_size``). That costs one more decode of
        its solid stream per such member, not one per member after it. When the
        caller read the member already, its size is filled and nothing runs.
        ``None`` when the read fails or does not fill the size; that is remembered,
        so a failed member is not read again.
        """
        if member.size is None and id(member) not in self._unmeasurable:
            try:
                with self._lazy_member_stream(member, register=False) as stream:
                    while stream.read(PASSWORD_CONFIRM_CHUNK_BYTES):
                        pass
            except ArchiveyError:
                # The caller meets the same error when it reads the member.
                pass
            if member.size is None:
                self._unmeasurable.add(id(member))
        return member.size

    @override
    def _solid_run(self, member: ArchiveMember) -> SolidRun | None:
        # Each open() of a solid member runs a fresh process. unrar decodes the
        # member's solid stream from its start (the synthetic archive). unar decodes
        # only the member's solid stream, which starts at a compressed member without
        # the solid flag, and skips stored members (``unar_dictionary_costs``).
        raw = member._raw
        if (
            not self._archive.is_solid
            or not isinstance(raw, RarMemberInfo)
            or not raw.is_payload_file()
            or raw.is_file_copy()
            or self._can_direct_read(raw)
            or self._decrypts_natively(raw)
        ):
            return None
        if self._unar_policy is None:
            if not has_packed_data(raw):
                # Read without a program, or refused for its password before a decode
                # (_open_member_with_program).
                return None
            return SolidRun(None, self._solid_prefix(member), _known_size_floor(member))
        if uses_no_dictionary(raw):
            return None
        return self._unar_solid_runs().get(id(member))

    def _unar_solid_runs(self) -> dict[int, SolidRun]:
        """Each compressed member's :class:`SolidRun` under ``unar``, by ``id``.

        The key is the archive index of the member that starts the solid stream, and
        the offset counts the earlier compressed entries of that stream. Streams are
        cut on :func:`uses_no_dictionary` alone, as ``unar_dictionary_costs`` cuts
        them, so a compressed entry that is not a payload file (a RAR3/4 symlink
        target) still starts a stream and counts toward the offset. Built once.
        """
        runs = self._unar_runs
        if runs is not None:
            return runs
        runs = {}
        start = -1
        offset = 0
        for index, member in enumerate(self._members):
            raw = member._raw
            if not isinstance(raw, RarMemberInfo) or uses_no_dictionary(raw):
                continue
            if not raw.file_solid or start < 0:
                start, offset = index, 0
            # A floor where a size is unknown (``_known_size_floor``): this feeds
            # the re-decode record only, never a pipe offset.
            size = 0 if _size_left_unknown(raw) else raw.file_size
            if raw.is_payload_file():
                runs[id(member)] = SolidRun(start, offset, size)
            offset += size
        self._unar_runs = runs
        return runs

    def _solid_prefix(self, target: ArchiveMember) -> int:
        """Unpacked bytes of earlier payload members in the target's solid stream.

        An ``unrar p`` run for a solid member re-decodes this prefix even though
        the pipe only emits the requested member: the synthetic archive starts at
        the stream start (:func:`solid_chain`). A read that falls back to the
        original archive decodes from the archive start, so this is a floor there.
        Zero when the archive is not solid — then the run starts at this member and
        the member-stream ``tell()`` is the whole re-decode cost.

        History rows are counted even without ``-ver``: ``-ver`` controls what
        unrar *emits*, not what it *decodes*, and a solid chain must decompress history
        to reach later members. This value is a ``RewindWarning.min_redecode_bytes``
        floor, not a pipe offset.
        """
        if not self._archive.is_solid:
            return 0
        start = solid_chain(self._archive.members, self._member_position(target)).start
        prefix = 0
        for member in self._members[start:]:
            raw = member._raw
            if not isinstance(raw, RarMemberInfo) or not raw.is_payload_file():
                continue
            if member is target:
                return prefix
            # A floor: an earlier member of unknown size counts as nothing.
            prefix += _known_size_floor(member)
        # Same payload-only walk as glob skip; _open_member is payload-only.
        raise AssertionError(
            "solid prefix target missing from the payload walk; uses member identity"
        )

    def _unknown_compression_error(
        self, member: ArchiveMember, version: str
    ) -> UnsupportedFeatureError:
        """The refusal for a member compressed with a version ``unrar`` cannot decode.

        ``unrar`` reports "Unknown method" and writes nothing for such a member,
        which used to surface as a truncation. The data is not short: it is in a
        format newer than the decoder, so this is ``UnsupportedFeatureError``, as
        for lzip version 0. Raised before any process is spawned, for both
        decompressors (see :meth:`RarMemberInfo.unknown_compression_version`).
        """
        return UnsupportedFeatureError(
            f"RAR member {quoted(member.name)} is compressed with {version}, which "
            "neither RAR decompressor archivey runs is known to decode (unrar 7.00 "
            'reports "Unknown method"), so switching decompressors does not help; it '
            "may need a newer version of RAR.",
            archive_name=self._archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )

    def _solid_after_undecodable_error(
        self, member: ArchiveMember, raw: RarMemberInfo, *, masked_unrar: bool
    ) -> UnsupportedFeatureError | CorruptionError | None:
        """The refusal for a member that an earlier member no program can decode keeps
        from being decoded, or ``None``: one of an unknown compression version, or one
        whose encryption record is damaged.

        When that member is in its solid stream, no program decodes it: decoding it
        means decoding that member first. With ``masked_unrar``, the read is the
        ``unrar`` one, addressed through an include mask, and a member in a later
        solid stream is refused too: with a mask, ``unrar`` decodes a solid archive
        from its start, stops at that member and writes nothing more
        (:func:`solid_after_undecodable`). Either used to surface as a
        truncation, or as a wrong password. Like the refusal of the earlier member
        itself, this is ``UnsupportedFeatureError`` for an unknown version and
        ``CorruptionError`` for damage, raised before any process is spawned.
        """
        block = self._solid_after_undecodable.get(id(raw))
        if block is None or not (block.same_stream or masked_unrar):
            return None
        refusal = (
            CorruptionError
            if block.blocker.encryption_damaged
            else UnsupportedFeatureError
        )
        return refusal(
            f"RAR member {quoted(member.name)} cannot be decoded: "
            + solid_after_undecodable_reason(block),
            archive_name=self._archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )

    def _check_dictionary_memory(
        self,
        member: ArchiveMember,
        cost: _DictionaryCost,
        *,
        program: str | None = None,
    ) -> None:
        """Refuse a read whose decompressor would allocate over ``max_decoder_memory``.

        ``cost`` comes from :attr:`_dictionary_costs`, from a solid chain
        (:func:`_chain_dictionary_cost`), or from :meth:`_pass_dictionary_costs` for a
        solid pass. Runs before the program is spawned and before a stream source is
        copied to disk for it.

        The message names the member whose header declared the dictionary, only when
        the member read does not declare that size itself, and says when the count is
        capped below it, so a caller can find both numbers. A declarer that shares the
        read member's name is named by its archive index instead.
        """
        if program is None:
            program = "unar" if self._unar_policy is not None else "unrar"
        counted_from = None
        if cost.declarer >= 0:
            source = self._members[cost.declarer]
            raw = member._raw
            # The member read declaring the same size is named in place of the
            # member that happened to declare it first.
            own = source is member or (
                isinstance(raw, RarMemberInfo) and raw.dictionary_size == cost.declared
            )
            if own:
                owner = "its own header"
            elif source.name == member.name:
                owner = (
                    "the header of an earlier entry with the same name "
                    f"(archive index {cost.declarer}, counting from 0)"
                )
            else:
                owner = f"the header of member {quoted(source.name)}"
            if cost.count < cost.declared:
                counted_from = (
                    f"the {cost.declared}-byte dictionary {owner} declares, capped at "
                    "the unpacked bytes the read decodes"
                )
            elif not own:
                counted_from = f"the dictionary {owner} declares"
        check_decoder_memory(
            cost.count,
            limits=self._config.decoder_limits,
            what=f"the RAR dictionary {program} needs for member {quoted(member.name)}",
            counted_from=counted_from,
            usage=self._usage,
        )

    def _pass_dictionary_costs(self) -> dict[int, _DictionaryCost]:
        """:attr:`_dictionary_costs` for one process that decodes the archive in order.

        A solid pass runs one process over every member, so a member's read also
        pays for the largest window an earlier member needed. ``unar`` starts a new
        dictionary for each solid stream, but the process's peak is still the
        largest one so far.
        """
        costs: dict[int, _DictionaryCost] = {}
        peak = _NO_DICTIONARY
        for member in self._members:
            peak = _larger_cost(peak, self._dictionary_costs[id(member)])
            costs[id(member)] = peak
        return costs

    @override
    def _open_member(self, member: ArchiveMember) -> MemberStreamParts:
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        if raw.is_file_copy():
            return self._open_file_copy(member)
        missing = self._missing_data_error(member, raw)
        if missing is not None:
            raise missing
        if raw.encryption_damaged:
            raise self._encryption_damaged_error(member)
        unknown_version = raw.unknown_compression_version()
        if unknown_version is not None:
            raise self._unknown_compression_error(member, unknown_version)

        if raw.is_directory and not (
            self._can_direct_read(raw)
            or (raw.encryption_unknown and self._is_directly_sliceable(raw))
        ):
            # unrar emits nothing for a directory entry (``extract.cpp`` returns from
            # the directory branch before any data), so only the directory data
            # archivey slices itself can be delivered: stored and not encrypted (or
            # stored with the encryption question still open, which the digest check
            # below settles). Compressed or encrypted data would reach unrar and
            # come back empty, so it is refused here, as unsupported, not corrupt.
            raise UnsupportedFeatureError(
                f"Directory {quoted(member.name)} declares data that archivey cannot "
                "deliver: unrar does not decode data stored under a directory entry, "
                "so only stored (uncompressed), unencrypted directory data can be read.",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        if self._can_direct_read(raw):
            mismatch = self._stored_sizes_error(member, raw)
            if mismatch is not None:
                raise mismatch
            inner: BinaryIO = self._direct_view(raw)
            return self._payload_parts(inner, member)

        if raw.encryption_unknown and self._is_directly_sliceable(raw):
            # This member's bytes are stored and sitting right there; the only thing
            # holding back the slice is that its header stopped before the encryption
            # record, so nothing read so far says whether they are plaintext. A digest
            # that survived the damage can still say, and needs no ``unrar``; when none
            # did, this raises. See ``_confirm_unsettled_plaintext``.
            self._confirm_unsettled_plaintext(raw, member)
            return self._payload_parts(self._direct_view(raw), member)

        if self._decrypts_natively(raw):
            return self._open_decrypted_stored(member, raw)

        lost_chain = self._lost_chain_error(member, raw)
        if lost_chain is not None:
            raise lost_chain

        cut = self._cut_data_error(member, raw)
        if cut is not None:
            raise cut

        # Only here, on the way to a program: archivey's own reads above do not
        # decode the members before this one. A member of a later solid stream is
        # refused only once the read is known to be ``unrar``'s
        # (:meth:`_open_member_with_program`).
        after_undecodable = self._solid_after_undecodable_error(
            member, raw, masked_unrar=False
        )
        if after_undecodable is not None:
            raise after_undecodable

        if self._decompressor is RarDecompressor.NONE:
            raise self._no_decompressor_refused(member, raw)

        if not self._natively_decryptable(raw):
            return self._open_member_with_program(member, raw)
        # A stored encrypted member ``cryptography`` would have decrypted here: a
        # missing program is then not the only way to read it, so the error says so.
        try:
            return self._open_member_with_program(member, raw)
        except PackageNotInstalledError as exc:
            crypto = as_reported(CRYPTO_REQUIREMENT, self._excluded)
            if crypto.reason:
                also = (
                    f"{crypto.name} would decrypt this stored member, but "
                    f"{crypto.reason}."
                )
            else:
                also = (
                    f"Or install {crypto.name} ({crypto.install_hint}): archivey "
                    "then decrypts this stored member itself."
                )
            raise PackageNotInstalledError(
                f"{raw_message_of(exc)} {also}",
                missing=(*exc.missing, crypto),
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            ) from exc

    def _open_decrypted_stored(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> MemberStreamParts:
        """Serve a :meth:`_natively_decryptable` member by decrypting its stored bytes.

        The password is picked as for an ``unrar`` read: a RAR5 PswCheck rejects a
        wrong one here, and a candidate list for a member with no usable check is
        judged by the digest over a decryption (:meth:`_stored_check`). A single
        password for such a member goes unjudged, as it does to ``unrar``; the digest
        check at the end of the read is its test, and :meth:`_watch_unverified`
        reports a read abandoned before it. The stream seeks: CBC restarts from any
        block, given the block before it.
        """
        if not self._crypto_usable():
            raise crypto_missing(
                "decrypting a stored RAR member",
                self._excluded,
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        params = self._stored_data_cipher(raw, self._stored_data_password(member, raw))
        view = self._direct_view(raw, raw.compress_size)
        with _close_on_error(view):
            plain = open_aes_decrypt_stream(
                view, params, owns_inner=True, excluded=self._excluded
            )
        note_crypto_use(self._usage)
        with _close_on_error(plain):
            # The ciphertext is padded to whole blocks; the member ends at its
            # unpacked size, and the padding after it is not content.
            trimmed: BinaryIO = SlicingStream(
                plain, length=raw.file_size, owns_inner=True, probe_source_size=False
            )
        with _close_on_error(trimmed):
            watched = self._watch_unverified(trimmed, member)
        with _close_on_error(watched):
            return self._payload_parts(watched, member)

    def _stored_data_password(self, member: ArchiveMember, raw: RarMemberInfo) -> str:
        """The password :meth:`_open_decrypted_stored` decrypts ``member`` with."""
        enc = raw.file_encryption
        password: str | None
        if enc is not None and _psw_check_usable(enc):
            password = self._passwords.checked_data_password(enc, member)
        else:
            password = self._unchecked_data_password(member)
        if password is None:
            raise EncryptionError(
                "Password required to read this encrypted member",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        return password

    def _open_encrypted_link_target(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> MemberStreamParts:
        """Open a RAR 2.9-4 symlink's encrypted, stored target for listing.

        RAR 2.9-4 records no password check, so one password goes to the read
        unjudged, and a wrong one decrypts to bytes of the right length. The target
        is small, so its CRC is checked first: a mismatch, or a candidate list whose
        every entry fails it, is a wrong password or damage, which nothing here can
        tell apart, and is reported as such
        (:meth:`_locked_link_target_report`) rather than as a damaged target.
        """
        # A candidate list whose every entry fails the same CRC arrives marked.
        password = self._stored_data_password(member, raw)
        if self._stored_digest_matches(raw, password) is False:
            error = EncryptionError(
                "The decrypted symlink target does not match its CRC32 checksum",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
            mark_unverified_data(error)
            raise error
        return self._open_decrypted_stored(member, raw)

    def _open_member_with_program(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> MemberStreamParts:
        """Serve ``member`` through ``unrar``, or ``unar`` when it is selected."""
        if self._unar_policy is not None:
            return self._open_member_with_unar(member, raw, self._unar_policy)

        # Both callers have already refused a member behind one of an unknown
        # version in its solid stream, on either route, before a probe or a copy.
        # Picked before the member's copy is reserved: a RAR3/4 candidate list is
        # judged by reading the member through a synthetic archive, which is removed
        # (nonsolid) or reused (a solid stream's) before this read reserves one, so
        # the member is not charged twice against the spool limit. A probe that
        # cannot name the member (no synthetic archive for it) is left to the mask
        # route below.
        early_password: str | None = None
        picked = False
        try:
            early_password = self._member_data_password(member)
            picked = True
        except UnsupportedFeatureError:
            pass
        if not has_packed_data(raw) and (
            early_password is not None or not raw.is_encrypted
        ):
            # ``rar -s`` packs nothing for an empty file. ``unrar`` would write
            # nothing either; the size and digest checks judge that as any output.
            return self._payload_parts(io.BytesIO(), member)
        synthetic = self._synthetic_file(member, raw)
        if synthetic is not None:
            assert picked, "the probe reads through a synthetic archive too"
            try:
                data_password = early_password
                has_hash = self._read_checks_digest(member, raw)
                spawn = self._synthetic_spawner(raw, synthetic)
                return self._open_spawned_member(
                    member,
                    lambda: spawn(data_password, has_hash),
                    synthetic=synthetic,
                )
            except BaseException:
                synthetic.close()
                raise

        spawner = self._unrar_spawner_by_name(member, raw)
        # ``unrar`` it is, on the original archive through a mask that selects the
        # member alone. Nothing has been spawned for the read yet.
        after_undecodable = self._solid_after_undecodable_error(
            member, raw, masked_unrar=True
        )
        if after_undecodable is not None:
            raise after_undecodable
        # Picked before anything is copied for ``unrar``: a RAR5 PswCheck rejects a
        # wrong candidate without spooling a stream source to disk. A RAR3/4 candidate
        # list is judged by running ``unrar``, so that one does copy.
        data_password = early_password if picked else self._member_data_password(member)
        # Prefer our fused digest check (including tweaked ConvertHashToMAC) over
        # unrar's exit code for corruption; wrong-password (11) still maps.
        has_hash = self._read_checks_digest(member, raw)
        return self._open_spawned_member(
            member, lambda: spawner(data_password, has_hash)
        )

    def _unrar_spawner(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> tuple[Callable[[str | None, bool], BinaryIO], Callable[[], None]]:
        """Check what ``unrar p`` needs to read ``member``; return its spawner and
        the cleanup that removes what the spawner wrote.

        Every refusal is decided here from the parsed member table; the read itself
        spawns nothing here.
        The spawner takes the password and whether the member has a digest archivey
        checks itself. On its first call it writes the file ``unrar`` reads: the
        member's synthetic archive, or a copy of a stream source. The cleanup
        removes the synthetic archive and gives back its spool charge; the copy of
        a stream source is the reader's, and stays.
        """
        synthetic = self._synthetic_file(member, raw)
        if synthetic is not None:
            return self._synthetic_spawner(raw, synthetic), synthetic.close
        return self._unrar_spawner_by_name(member, raw), _no_cleanup

    def _plain_mask(self, member: ArchiveMember) -> str | None:
        """The mask text that selects ``member`` alone in the original archive, or
        ``None`` (:func:`_plain_unrar_masks`).

        ``None`` for every member when a volume's walk stopped at a damaged header
        (``RarArchive.damaged``): ``unrar`` follows a damaged header's sizes without
        the walk's confirmation and may see headers the listing does not hold, so no
        name is known to select one member. A cut volume
        (``truncated``) ends the file, so it hides no header ``unrar`` could reach.
        ``None`` for a member salvage found past damage: ``unrar`` reading the
        original archive stops at the damage, before it.
        """
        raw = member._raw
        if isinstance(raw, RarMemberInfo) and raw.found is not None:
            return None
        masks = self._plain_masks
        if masks is None:
            masks = (
                {}
                if self._archive.damaged is not None
                else _plain_unrar_masks(
                    self._members,
                    rar5=self._archive.version == 5,
                    non_ascii=unrar_mask_carries_non_ascii(),
                    windows=unrar_matches_names_as_windows(),
                    name_max=unrar_plain_name_max(self._unrar_program),
                )
            )
            self._plain_masks = masks
        return masks.get(id(member))

    def _unrar_spawner_by_name(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> Callable[[str | None, bool], BinaryIO]:
        """The spawner of a read of the original archive with an ``-n`` mask.

        Taken only when no synthetic archive serves the read: a large member of a
        source on disk (:data:`_SYNTHETIC_IN_PLACE_THRESHOLD`), a RAR 1.5-4 member
        joined past 4 GiB with no 64-bit size fields, or a solid member whose chain
        has data out of reach. The mask is the member's plain name
        (:meth:`_plain_mask`), which selects it alone, so the pipe holds the member
        and nothing else. A member with no plain name raises
        ``UnsupportedFeatureError``: no mask is trusted to select it alone.
        """
        name = self._plain_mask(member)
        if name is None:
            raise UnsupportedFeatureError(
                f"RAR member {quoted(member.name)} cannot be read through unrar: no "
                "copy of it can be made for unrar (a RAR 1.5-4 member joined past "
                "4 GiB with no 64-bit size fields, or a solid stream with data out "
                "of reach), and its name is not plain enough to select it alone in "
                f"the original archive. {UNAR_BY_POSITION_HINT}",
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            )
        version_control = raw.is_file_version_history()
        # The mask selects the target alone: only its own decode counts (in a solid
        # archive, its count already covers the stream before it).
        self._check_dictionary_memory(member, self._dictionary_costs[id(member)])

        # Only on spawn, so a stream source is not spooled to disk to reach a refusal.
        def _spawn(data_password: str | None, has_hash: bool) -> BinaryIO:
            path = self._spool.unrar_path_for(raw.volume_index)
            proc, stdout = open_unrar_p(
                path,
                password=data_password,
                member=name,
                version_control=version_control,
                rar5=self._archive.version == 5,
                program=self._unrar_program,
                usage=self._usage,
            )
            owned = _UnrarOwnedStream(
                stdout,
                proc,
                named_member=True,
                has_verifiable_hash=has_hash,
                password_in_doubt=functools.partial(self._password_in_doubt, member),
            )
            with _close_on_error(owned):
                return self._track_decompressed(owned)

        return _spawn

    def _synthetic_file(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> _SyntheticRead | None:
        """The synthetic archive an ``unrar`` read of ``member`` gets, or ``None``.

        A nonsolid member gets a file of its own; a solid member, its stream's file
        (:meth:`_solid_synthetic`). ``None`` reads the original archive with an
        include mask instead: a member of an archive on disk whose file
        would pass :data:`_SYNTHETIC_IN_PLACE_THRESHOLD` packed bytes or the spool
        limit, and a RAR 1.5-4 member joined past 4 GiB without 64-bit size fields.
        A stream source falls back only for that unsupported header, and then
        copies the whole archive. Its member over the threshold, or over what the
        spool limit has room for, is fed to ``unrar`` as rolling volumes
        (:class:`_RollingRead`) when that ``unrar`` reads them; otherwise a copy
        over the spool limit raises ``ResourceLimitError`` for that copy's bytes
        alone, and records nothing: a later copy that fits still goes ahead.

        Each header is read again here, before anything is spawned, and checked
        against the listing (``CorruptionError`` when it differs). A nonsolid copy
        is charged now and written on the first spawn; a solid stream grows now.
        """
        if self._archive.is_solid:
            return self._solid_synthetic(member, raw)
        # The member alone: no other member's dictionary is decoded.
        self._check_dictionary_memory(member, self._dictionary_costs[id(member)])
        in_place = bool(self._spool.paths) and self._plain_mask(member) is not None
        if in_place and raw.compress_size > _SYNTHETIC_IN_PLACE_THRESHOLD:
            return None
        entry = self._synthetic_entry(member.name, raw, 0)
        if entry is None:
            return None
        # A stream source's member over the threshold, or one the spool limit has
        # no room to copy, is fed to unrar one volume at a time instead.
        rolling = not in_place and self._rolling_ok()
        if rolling and entry.size > _SYNTHETIC_IN_PLACE_THRESHOLD:
            return _RollingRead(lambda: [entry], None, solid=False)
        charge = SyntheticArchive.overhead(self._archive.version) + entry.size
        with self._spool.lock:
            if not self._synthetics.reserve(
                charge,
                member.name,
                "this member's packed bytes",
                fallback=in_place or rolling,
            ):
                if rolling:
                    return _RollingRead(lambda: [entry], None, solid=False)
                return None
            return self._synthetics.add_file(self._archive.version, [entry], charge)

    def _synthetic_entry(
        self, name: str, raw: RarMemberInfo, position: int
    ) -> SyntheticMember | None:
        """``raw`` as the ``position``-th member of a synthetic archive, its header
        read again and checked against the listing; ``None`` when the header cannot
        be written (:class:`SyntheticUnsupported`)."""
        (volume, offset, size), part_size, join = member_headers(raw)
        with self._translated_errors(name):
            stored = read_stored_header(
                self._read_source_at,
                self._archive,
                volume_index=volume,
                offset=offset,
                size=size,
                header_keys=(
                    self._header_keys() if self._archive.has_header_encryption else None
                ),
                excluded=self._excluded,
                damaged=raw.header_damaged,
            )
            check_against_listing(stored, raw, part_size=part_size)
        try:
            header = patch_header(
                stored,
                name=placeholder_name(position),
                data_size=raw.compress_size,
                join=join,
            )
        except SyntheticUnsupported:
            return None
        return SyntheticMember(
            header=header,
            data=lambda: self._entry_data(raw),
            data_size=raw.compress_size,
        )

    def _entry_data(self, raw: RarMemberInfo) -> list[tuple[BinaryIO, int]]:
        """The streams of ``raw``'s packed data for a synthetic archive, in order,
        each with its length."""
        parts = raw.data_parts or [(raw.data_offset, raw.compress_size)]
        shared = self._shared
        return [(shared.view(start, length), length) for start, length in parts]

    def _member_position(self, member: ArchiveMember) -> int:
        """``member``'s index in the member list, which is the parsed list's order."""
        positions = self._member_positions
        if positions is None:
            positions = {id(m): i for i, m in enumerate(self._members)}
            self._member_positions = positions
        return positions[id(member)]

    def _solid_synthetic(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> _SyntheticRead | None:
        """The read of a solid ``member`` from its stream's synthetic archive.

        The chain runs from the member's solid stream start to it
        (:func:`solid_chain`); ``unrar`` decodes the chain and prints the target,
        which the mask names. Only what the stream's file lacks is copied. While
        another read holds that file, a read further in starts a new generation
        (:class:`_SolidStream`). ``None`` when a member of the chain has data out
        of reach (a volume missing), or for the fallbacks of
        :meth:`_synthetic_file`.
        """
        target = self._member_position(member)
        members = self._archive.members
        span = solid_chain(members, target)
        chain = [i for i in span if has_packed_data(members[i])]
        if not chain or chain[-1] != target:
            return None
        if not all(_data_is_reachable(members[i]) for i in chain):
            return None
        # The chain alone: a member before the stream start is not decoded.
        self._check_dictionary_memory(member, _chain_dictionary_cost(members, span))
        in_place = bool(self._spool.paths) and self._plain_mask(member) is not None
        overhead = SyntheticArchive.overhead(self._archive.version)
        what = "the packed bytes of this member's solid stream up to it"
        mask = placeholder_mask(len(chain) - 1, raw, self._archive.version)
        with self._spool.lock:
            current, stream, have = self._synthetics.touch_stream(
                chain, self._archive.version
            )
            if have >= len(chain):
                return self._synthetics.hold_stream(stream, mask)
            # Made before the charge: a header that cannot be written then takes no
            # room.
            entry = self._synthetic_entry(member.name, members[chain[have]], have)
            if entry is None:
                return None
            charge = sum(
                member_size_bound(members[chain[position]], position)
                for position in range(have, len(chain))
            )
            if stream.file is None:
                charge += overhead
            if in_place and stream.size() + charge > _SYNTHETIC_IN_PLACE_THRESHOLD:
                return None
            # A stream source's chain the spool limit has no room to keep is fed
            # to unrar one volume at a time instead, each read from the stream start.
            rolling = not in_place and self._rolling_ok()
            if not self._synthetics.reserve(
                charge,
                member.name,
                what,
                fallback=in_place or rolling,
                keep=stream,
            ):
                if rolling:
                    return self._rolling_chain(member, chain, mask)
                return None
            rest = self._pass_entries(
                chain[have + 1 :], first=have + 1, name=member.name
            )
            entries = itertools.chain((entry,), rest)
            try:
                return self._synthetics.grow_stream(
                    chain[0], current, stream, chain[have:], entries, charge, mask
                )
            except SyntheticUnsupported:
                return None  # what was written of the chain is taken back

    def _rolling_ok(self) -> bool:
        """Whether reads may be fed rolling volumes (``rar.rolling``): ``unrar`` is the
        program, and a version they were measured on. Asked once per reader."""
        ok = self._rolling_volumes
        if ok is None:
            try:
                ok = self._unar_policy is None and unrar_reads_rolling_volumes(
                    self._unrar_program
                )
            except ArchiveyError:
                ok = False  # no usable unrar: the read refuses as it does today
            self._rolling_volumes = ok
        return ok

    def _rolling_chain(
        self, member: ArchiveMember, chain: list[int], mask: str
    ) -> _RollingRead | None:
        """A solid ``member``'s chain (archive indices ``chain``) as a rolling read,
        or ``None`` when a header cannot be written (:class:`SyntheticUnsupported`).
        Under ``RarSpool.lock``; every header is read again and checked here."""
        members = self._archive.members
        entries = []
        for position, index in enumerate(chain):
            entry = self._synthetic_entry(member.name, members[index], position)
            if entry is None:
                return None
            entries.append(entry)
        return _RollingRead(lambda: entries, mask, solid=True)

    def _start_rolling(
        self,
        entries: Iterable[SyntheticMember],
        *,
        name: str,
        what: str,
        password: str | None,
        mask: str | None,
        solid: bool,
        named_member: bool,
        has_hash: bool,
        password_in_doubt: Callable[[], bool],
        holds_undecryptable: Callable[[], bool] | None = None,
    ) -> BinaryIO:
        """Start ``unrar`` on ``entries`` written as rolling volumes; return its
        output, which owns the process, the volumes and their spool charge.

        One volume is charged: no volume is larger. A charge over the spool limit
        raises ``ResourceLimitError`` naming ``what``, and so does one that only
        other reads' copies keep out.
        """
        version = self._archive.version
        volume_bytes = charge = _rolling_volume_bytes(self._config.spool_limits)
        with self._spool.lock:
            if not self._synthetics.reserve(charge, name, what, fallback=False):
                raise AssertionError("a refused spool charge check_fits let through")

        def release() -> None:
            with self._spool.lock:
                self._spool.budget(None).release(charge)

        volumes: RollingVolumes | None = None
        try:
            volumes = RollingVolumes(
                version, entries, solid=solid, volume_bytes=volume_bytes
            )
            proc, stdout, feeder = start_rolling_unrar(
                volumes,
                password=password,
                member=mask,
                version_control=True,
                rar5=version == 5,
                program=self._unrar_program,
                usage=self._usage,
                # By this module's name, so a test that wraps it sees this run.
                opener=open_unrar_p,
            )
        except BaseException:
            try:
                if volumes is not None:
                    volumes.close()
            finally:
                release()
            raise
        return _RollingUnrarStream(
            stdout,
            proc,
            feeder,
            volumes,
            release,
            on_read=None if self._source is None else self._source.flush_progress,
            named_member=named_member,
            has_verifiable_hash=has_hash,
            password_in_doubt=password_in_doubt,
            holds_undecryptable=holds_undecryptable,
        )

    def _read_source_at(self, offset: int, size: int) -> bytes:
        view = self._shared.view(offset, size)
        try:
            return read_exact(view, size)
        finally:
            view.close()

    def _header_keys(self) -> HeaderKeys:
        """The header keys of this ``-hp`` archive.

        The header password is the one the listing decrypted with; the KDF cache
        already holds its derivation. Raises ``CorruptionError`` when the listing
        decrypted with the empty password.
        """
        password = self._unrar_password
        if password is None:
            # The listing decrypted with the empty password, which ``unrar`` takes
            # as no password at all. Only a damaged or crafted archive gets this
            # far: its crypt header has no password check (RARLAB's ``rar -hp``
            # always writes one), so any candidate "decrypts" it, and no writer
            # encrypts headers under the empty password. No other password helps,
            # so this is damage, not a password problem.
            raise CorruptionError(
                "RAR archive's crypt header has no password check and its headers "
                "decrypted with the empty password, which no writer uses"
            )
        return HeaderKeys(self._passwords.kdf_cache, password)

    def _synthetic_spawner(
        self, raw: RarMemberInfo, synthetic: _SyntheticRead
    ) -> Callable[[str | None, bool], BinaryIO]:
        """Spawn ``unrar p`` on ``synthetic``, which holds ``raw``.

        A file of ``raw`` alone needs no ``-n`` mask: ``unrar`` prints the only
        member. A solid chain's file gets ``raw``'s placeholder name. ``-ver``
        always, so a history row is not skipped.
        """
        in_doubt = functools.partial(self._password_in_doubt, self._member_for(raw))

        def _spawn(data_password: str | None, has_hash: bool) -> BinaryIO:
            if isinstance(synthetic, _RollingRead):
                rolling = self._start_rolling(
                    synthetic.entries(),
                    name=self._member_for(raw).name,
                    what="one volume of this member's packed bytes",
                    password=data_password,
                    mask=synthetic.mask,
                    solid=synthetic.solid,
                    named_member=True,
                    has_hash=has_hash,
                    password_in_doubt=in_doubt,
                )
                with _close_on_error(rolling):
                    return self._track_decompressed(rolling)
            proc, stdout = open_unrar_p(
                synthetic.path(),
                password=data_password,
                member=synthetic.mask,
                version_control=True,
                rar5=self._archive.version == 5,
                program=self._unrar_program,
                usage=self._usage,
            )
            owned = _UnrarOwnedStream(
                stdout,
                proc,
                named_member=True,
                has_verifiable_hash=has_hash,
                password_in_doubt=in_doubt,
            )
            with _close_on_error(owned):
                return self._track_decompressed(owned)

        return _spawn

    def _drawing_solid_prefix(
        self, member: ArchiveMember, spawn: Callable[[], BinaryIO]
    ) -> Callable[[], BinaryIO]:
        """``spawn``, drawing from the reader's budget the solid prefix each run
        decodes and does not emit (:meth:`_solid_run`), before the process starts:
        the pipe's own bytes are drawn as they are read, the prefix is not. A prefix
        that does not fit is refused, drawing nothing, before any process runs."""
        budget = self._nest
        run = self._solid_run(member) if budget is not None else None
        if budget is None or run is None or run.offset <= 0:
            return spawn
        prefix = run.offset

        def drawing_spawn() -> BinaryIO:
            budget._draw_whole(
                prefix, "the solid prefix its decompressor decodes first"
            )
            return spawn()

        return drawing_spawn

    def _open_spawned_member(
        self,
        member: ArchiveMember,
        spawn: Callable[[], BinaryIO],
        *,
        synthetic: _SyntheticRead | None = None,
    ) -> MemberStreamParts:
        """Wrap one member's decompressor pipe: respawn on rewind, verify, count.

        ``spawn`` starts the process and returns a stream that owns it, already
        counted by ``_track_decompressed``. The same wrapping serves ``unrar`` and
        ``unar``.
        """
        # Spawn now so PackageNotInstalledError / a missing stdout pipe surface at
        # open(), and so a spawn-count right after open() is 1 (the live-stream
        # gate's "refused second open does not spawn" pin). Password and
        # corruption still map on the completing read — the exit status is only
        # known after the process ends. The boundary maps a stream source closed
        # before its first spool to disk, as every format's member open does.
        spawn = self._drawing_solid_prefix(member, spawn)
        with self._translated_errors(member.name):
            inner = spawn()
        try:
            rewind: RewindWarning | None = None
            if self._seek_declared():
                inner = RespawnStream(
                    spawn,
                    inner,
                    # ``None`` for a member of unknown size: the stream learns it at
                    # the end of the program's output.
                    size=member.size,
                    what="unrar output",
                )
                rewind = RewindWarning(
                    codec_name="rar",
                    suggest_install=False,
                    min_redecode_bytes=self._solid_prefix(member),
                )
            inner = self._watch_unverified(inner, member)
            if synthetic is not None:
                inner = _ClosesSyntheticFile(inner, synthetic)
            # Folder/pipe output already counted; avoid double-counting at the member wrap.
            # Fused verify in _payload_parts bounds/checks declared size + digests.
            return self._payload_parts(
                inner, member, track_output=False, rewind_warning=rewind
            )
        except BaseException:
            inner.close()
            raise

    def _password_in_doubt(self, member: ArchiveMember) -> bool:
        """Whether ``member`` is decrypted with a password that nothing confirmed.

        ``False`` for a member that is not encrypted, one a password check or the
        archive's encrypted headers vouch for, and one whose own CRC settled the
        candidate list.
        """
        raw = member._raw
        assert isinstance(raw, RarMemberInfo)
        if not raw.is_encrypted or self._archive.has_header_encryption:
            return False
        enc = raw.file_encryption
        if enc is not None and _psw_check_usable(enc):
            return False
        return not self._passwords.confirmed(member)

    def _any_password_in_doubt(self) -> bool:
        """:meth:`_password_in_doubt` of a pass's output, which holds many members."""
        return any(self._password_in_doubt(member) for member in self._members)

    def _any_encryption_damaged(self) -> bool:
        """Whether a member listed so far has an encryption record that cannot be read."""
        return any(
            isinstance(member._raw, RarMemberInfo) and member._raw.encryption_damaged
            for member in self._members
        )

    def _content_error(
        self, member: ArchiveMember
    ) -> Callable[[CorruptionError], ArchiveyError] | None:
        """What a length or checksum mismatch in ``member``'s data raises, when the
        password is in doubt: the ``EncryptionError`` that names both causes, as ZIP,
        7z and ARJ raise. ``None``, for the plain ``CorruptionError``, when it is not.
        """
        if not self._password_in_doubt(member):
            return None
        return lambda _mismatch: unverified_data_error(
            f"The data of RAR member {quoted(member.name)} does not match its size or "
            "checksum: the password may be wrong, or the data damaged"
        )

    def _watch_unverified(self, stream: BinaryIO, member: ArchiveMember) -> BinaryIO:
        """Wrap ``stream`` to report an abandoned read of a member no check vouched for.

        RAR3/4 file data has no password check value, so ``unrar`` decodes with
        whatever password it is given, and only the CRC at the member's end tells a
        wrong key. Before that it can stream the wrong key's bytes: always for a stored
        member, and for about three wrong passwords in ten on a compressed one
        (unrar 7.00, dev-docs/formats/rar.md §2.2). A caller who reads a prefix and
        closes never reaches the CRC, so the close reports it. A RAR5 record's 64-bit
        PswCheck vouches for the password, and so does a header-encrypted archive's
        header decryption, which the password passed CRC by CRC; neither is watched.

        The test is the parser's ``is_encrypted``, not the member's wider
        ``encrypted`` (which adds ``encryption_unknown``), on purpose. A member whose
        extra-area walk stopped before its encryption record never meets a key: a
        stored one is proved plaintext by ``_confirm_unsettled_plaintext`` or
        refused, and ``unrar`` reads the same damaged header, so it never sees the
        encryption marker and derives no key. There is no wrong-key prefix to report.
        """
        if not self._password_in_doubt(member):
            return stream
        return self._watch_unverified_read(
            stream,
            member,
            size=member.size,
            check="no_password_check",
            format_label="RAR",
            digest="checksum",
            why="it carries no password check",
        )

    def _unar_password(
        self, member: ArchiveMember | None, password: str | None
    ) -> str | None:
        """``password`` if ``unar`` can use it; refuse one it cannot."""
        if password is not None and not unar_password_supported(password):
            raise self._unar_refused(member, REFUSE_NON_ASCII_PASSWORD)
        return password

    def _no_decompressor_refused(
        self, member: ArchiveMember, raw: RarMemberInfo
    ) -> UnsupportedFeatureError:
        """The refusal for a member only an external program can read, under ``NONE``."""
        if not raw.is_stored:
            why = "it is compressed"
        elif raw.is_encrypted:
            # Stored but not ``_natively_decryptable``: split across volumes, or the
            # RAR 2.0 cipher, or sizes or a record the AES decryption cannot use.
            why = "it is encrypted in a form archivey does not decrypt itself"
        else:
            # A stored member whose parts were not all found: a split member missing
            # its other volumes. Its parts are joined natively when they are present.
            why = "it is split across volumes and not every part was found"
        return UnsupportedFeatureError(
            f"Cannot read RAR member {quoted(member.name)}: {why}, and only an external "
            "program (unrar or unar) can read it. RarOptions.decompressor is "
            "'none', which rules them out. Set it to 'unrar' to read the member.",
            archive_name=self._archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )

    def _unar_refused(
        self, member: ArchiveMember | None, reason: str
    ) -> UnsupportedFeatureError:
        if member is None:
            return UnsupportedFeatureError(
                f"Cannot read RAR member data: {reason}",
                archive_name=self._archive_name,
                source_format=ArchiveFormat.RAR,
            )
        return UnsupportedFeatureError(
            f"Cannot read RAR member {quoted(member.name)}: {reason}",
            archive_name=self._archive_name,
            member_name=member.name,
            source_format=ArchiveFormat.RAR,
        )

    def _open_member_with_unar(
        self,
        member: ArchiveMember,
        raw: RarMemberInfo,
        policy: UnarRarPolicy,
    ) -> MemberStreamParts:
        """Serve one member from ``unar -i <index>``.

        The member is named by its entry index, not by its stored name, so none of the
        ``unrar`` include-mask handling applies: no sibling can match, and a glob name
        costs nothing extra. The refusals are the ones ``unar`` needs instead
        (:class:`UnarRarPolicy`), decided from the parse before anything is spooled or
        spawned.
        """
        return self._open_spawned_member(
            member,
            self._unar_member_spawner(member, raw, policy),
        )

    def _unar_member_spawner(
        self,
        member: ArchiveMember,
        raw: RarMemberInfo,
        policy: UnarRarPolicy,
    ) -> Callable[[], BinaryIO]:
        """Check what ``unar -i <index>`` needs for this member; return its spawner."""
        spawn = self._unar_spawner(member, raw, policy)
        # Picked the way the ``unrar`` path picks it, before anything is copied: a
        # RAR5 PswCheck rejects a wrong candidate here, without spawning ``unar``.
        data_password = self._unar_password(member, self._member_data_password(member))
        return lambda: spawn(data_password, self._read_checks_digest(member, raw))

    def _unar_spawner(
        self,
        member: ArchiveMember,
        raw: RarMemberInfo,
        policy: UnarRarPolicy,
    ) -> Callable[[str | None, bool], BinaryIO]:
        """The refusals and dictionary check for ``unar -i <index>``; a spawner by
        password and whether archivey checks a digest of the output."""
        refusal = policy.member_refusal(raw)
        if refusal is not None:
            raise self._unar_refused(member, refusal)
        self._check_dictionary_memory(
            member, self._dictionary_costs[id(member)], program="unar"
        )
        # ``unar`` answers a wrong password with no output and exit 0.
        # Not for a member of unknown size, which may be empty: its digest judges
        # the empty output instead.
        empty_means_wrong_password = (
            raw.is_encrypted and member.size is not None and member.size > 0
        )
        index = policy.entry_index(raw)

        def _spawn(data_password: str | None, has_digest: bool) -> BinaryIO:
            data_password = self._unar_password(member, data_password)
            path = self._unar_archive_path(member)
            proc, stdout = open_unar_stdout(
                path,
                [index],
                purpose=UNAR_PURPOSE,
                password=data_password,
                program=self._unar_program,
                usage=self._usage,
            )
            owned = UnarOutputStream(
                stdout,
                proc,
                has_verifiable_digest=has_digest,
                empty_means_wrong_password=empty_means_wrong_password,
            )
            with _close_on_error(owned):
                return self._track_decompressed(owned)

        return _spawn

    def _iter_solid_with_unar(
        self, policy: UnarRarPolicy, copies: FileCopyPass
    ) -> Iterator[tuple[ArchiveMember, ArchiveStreamImpl | None]]:
        """The solid pass over one all-entries ``unar`` run.

        Driven by :meth:`_drive_solid_pass`, as the ``unrar`` pass is: one process, spawned
        on the first read, demultiplexed by :class:`SolidBlockReader`. The offsets come
        from :meth:`UnarRarPolicy.solid_pass_offset` because ``unar`` emits a different
        set of entries than ``unrar p`` (history rows always, RAR3/4 symlink targets
        too), or only the entries the policy names. A refused member raises on its first
        read, so a pass that only lists, or skips it, is not refused.

        A member with no digest to check is not served from this run: it gets its own
        ``unar -i <index>`` run, as :meth:`_open_member_with_unar` would give it. When
        ``unar`` 1.10.1 drops a member from this run (exit 0), the bytes at that
        member's offset are the next members' or stale window bytes, often enough of
        them to pass the size check; only a digest tells them from the member's. A run
        of one entry writes that entry exactly or not at all, which the size check
        catches.
        """

        def _spawn() -> BinaryIO:
            password = self._unar_password(None, self._archive_data_password())
            path = self._unar_archive_path(None)
            proc, stdout = open_unar_stdout(
                path,
                policy.solid_pass_indexes,
                purpose=UNAR_PURPOSE,
                password=password,
                program=self._unar_program,
                usage=self._usage,
            )
            # Every member read from this pipe is checked against its declared
            # size and its stored CRC32 or BLAKE2sp; a member without one is read
            # by its own run instead (``_plan``). unar 1.10.1 drops a compressed
            # RAR5 member when a Huffman lookup peeks past its packed data, exit 0
            # (``scripts/investigations/find_unar_probe_member.py``); the bytes
            # then read in its place are later members' or stale window bytes,
            # which the digest catches and the size check often does not. The
            # exit status adds nothing. A wrong password gives no output at all,
            # reported as such when a password was needed.
            return UnarOutputStream(
                stdout,
                proc,
                has_verifiable_digest=True,
                empty_means_wrong_password=(
                    policy.solid_pass_needs_password()
                    and policy.solid_pass_emits_data()
                ),
            )

        def _refuse(member: ArchiveMember, reason: str) -> BinaryIO:
            raise self._unar_refused(member, reason)

        # Running byte totals of the run's members of unknown size, measured in run
        # order as later members need them: ``totals[i]`` covers the first ``i``.
        totals = [0]

        def unknown_bytes(count: int) -> int | None:
            unknown = policy.solid_pass_unknown
            while len(totals) <= count:
                member = self._member_for(unknown[len(totals) - 1])
                measured = self._measured_size(member)
                if measured is None:
                    # Its own read failed: nothing after it can be placed.
                    return None
                totals.append(totals[-1] + measured)
            return totals[count]

        def _plan(
            member: ArchiveMember,
            raw: RarMemberInfo,
            size: int | None,
            has_digest: bool,
        ) -> int | Callable[[], BinaryIO] | None:
            if raw.found is not None:
                # Not in ``unar``'s run over the original archive; a stored one is
                # read by archivey, the others are refused (``member_refusal``).
                return None
            block = self._solid_after_undecodable.get(id(raw))
            if block is not None and block.same_stream:
                # Left out of the run (``member_refusal``) and served as ``open()``
                # serves it, as in the ``unrar`` pass. A member of a later stream
                # is in the run: ``unar`` reads it.
                return None
            refusal = policy.solid_pass_refusal(raw)
            if refusal is not None:
                return lambda: _refuse(member, refusal)
            offset = policy.solid_pass_offset(raw)
            if offset is not None:
                # The run's bytes of each earlier member of unknown size come first.
                skipped = unknown_bytes(policy.solid_pass_unknown_before(raw))
                offset = None if skipped is None else offset + skipped
            if not has_digest or offset is None:
                # No digest would catch misplaced bytes from the shared run (above),
                # or the run has no place for the member: one of unknown size, or
                # one after a member whose own read failed (``_measured_size``).
                return lambda: self._watch_unverified(
                    self._unar_member_spawner(member, raw, policy)(), member
                )
            return offset

        yield from self._drive_solid_pass(copies, _spawn, _plan)

    @override
    def _get_archive_info(self) -> ArchiveInfo:
        is_solid = self._archive.is_solid
        cost = CostReceipt(
            # A header-to-header walk at open; a RAR5 quick-open record saves the
            # seeks, not the parse.
            listing_cost=ListingCost.REQUIRES_SCANNING,
            access_cost=AccessCost.SOLID if is_solid else AccessCost.DIRECT,
            stream_capability=StreamCapability.SEEKABLE,
            # RAR solid is one continuous compression context; block count is unknown.
            solid_block_count=None,
            notes=self._cost_notes,
        )
        is_multivolume = (
            self._archive.is_volume
            or self._volume_count > 1
            or self._spool.set_size() > 1
        )
        archive_comment = self._archive.comment
        assert not isinstance(archive_comment, _Rar3Comment)
        info_extra = ArchiveInfoExtra(
            {RarExtra.VOLUME_COUNT: max(self._volume_count, self._spool.set_size())}
        )
        return ArchiveInfo(
            format=ArchiveFormat.RAR,
            format_version=str(self._archive.version),
            is_solid=is_solid,
            member_count=len(self._members),
            comment=archive_comment,
            is_encrypted=self._archive.has_header_encryption,
            is_multivolume=is_multivolume,
            cost=cost,
            extra=info_extra,
        )

    @override
    def _close_archive(self) -> None:
        self._synthetics.close()
        with self._spool.lock:
            self._shared.close()
            self._spool.discard_files()


class RarReadBackend(ReadBackend):
    """Backend factory for RAR archives."""

    FORMATS: tuple[ArchiveFormat, ...] = (ArchiveFormat.RAR,)
    EXTENSIONS: Mapping[str, ArchiveFormat] = {
        ".rar": ArchiveFormat.RAR,
        ".cbr": ArchiveFormat.RAR,
    }
    MAGIC: tuple[MagicSignature, ...] = (
        MagicSignature(0, RAR5_ID, ArchiveFormat.RAR),
        MagicSignature(0, RAR_ID, ArchiveFormat.RAR),
    )
    # Both ids, so the scan resolves RAR4 vs RAR5 by which one comes first rather than
    # matching their shared `Rar!\x1a\x07` prefix and re-reading to disambiguate.
    SFX_MAGIC: tuple[MagicSignature, ...] = MAGIC
    SFX_HIT_VALIDATOR = staticmethod(validate_rar_main_header)
    SFX_PARSER_SCANS = True
    SUPPORTS_PASSWORD = True
    USES_ENCODING = True  # for RAR 1.5-4 names stored as 8-bit bytes
    # Salvage mode searches past damage for the next header (``rar.search``). It
    # needs a seekable source: ``RarForwardReader`` (an archive inside another one)
    # records SALVAGE_UNAVAILABLE instead.
    SUPPORTS_SALVAGE = True
    # Read front to back by ``RarForwardReader``, with RARLAB unrar 7.00 or later.
    SUPPORTS_STREAMING_NON_SEEKABLE = True
    OPTIONAL_DEPENDENCY = None

    @classmethod
    @override
    def missing_programs(cls, config: ArchiveyConfig) -> tuple[MissingComponent, ...]:
        # Independent of ``RarOptions.decompressor``: the query answers for the default
        # ``AUTO``, which uses unrar when one is usable. ``unrar_path`` decides which
        # binary that is.
        return rarlab_unrar_missing(
            _program_path(format_options_of(config, RarOptions).unrar_path)
        )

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
    ) -> RarReader:
        del format
        reader_cls = RarReader
        if not source.seekable():
            # Only open_pipe() gets here with such a source (open_archive refuses
            # one in every other mode). Imported here: that module builds on this one.
            from archivey.internal.backends.rar.forward_reader import (
                RarForwardReader,
            )

            reader_cls = RarForwardReader
        return reader_cls(
            source,
            streaming,
            passwords,
            encoding,
            archive_name,
            config,
            collector=collector,
            member_streams=member_streams,
            open_site=open_site,
            start_offset=start_offset,
            end_offset=end_offset,
            program_resources=program_resources,
        )
