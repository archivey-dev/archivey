"""RAR policy for the ``unar`` data path: what ``unar`` may read, and where its bytes land.

The process layer is :mod:`archivey.internal.external.unar` and knows nothing about RAR.
This module holds the RAR facts that decide how :mod:`.reader` uses it, all taken
from the native parse before any process starts:

- **Entry indexes.** ``unar -i`` addresses an entry by its position in ``lsar``'s list,
  which for RAR is one entry per FILE header in archive order, a file split across
  volumes counted once. That is the order of :attr:`RarArchive.members`.
- **What an all-entries run emits.** ``unar -o -`` with no index writes each entry's
  unpacked bytes in archive order. That differs from ``unrar p``: every file-version
  history row is included (``unrar`` needs ``-ver``), a RAR3/4 symlink emits its stored
  target, and a directory or a RAR5 redirect emits nothing.
- **Dictionary cost.** What ``unar`` allocates for a member's dictionary, checked
  against ``DecoderLimits.max_decoder_memory`` before it runs
  (:func:`unar_dictionary_costs`).
- **Refusals.** The reads ``unar`` 1.10 is known to get wrong. Each is refused with
  ``UnsupportedFeatureError`` before ``unar`` runs, because ``unar`` reports several of
  them with exit 0. RAR5 encryption is read, with the password on ``unar``'s command
  line (see :mod:`archivey.internal.external.unar`).

Measurements: ``dev-docs/investigations/alternative-rar-decompressors.md`` and
``scripts/investigations/exploration/rar_decompressor_matrix.py``.
"""

from __future__ import annotations

from dataclasses import dataclass

from archivey.internal.backends.rar.headers import (
    RarArchive,
    RarMemberInfo,
    walked_members,
)
from archivey.terminal import quoted

# Compression versions below 2.0 are decoded by a separate RAR 1.5 algorithm, which
# only matters when the data is compressed.
_FIRST_UNAR_SAFE_EXTRACT_VERSION = 20

UNAR_PURPOSE = "to read RAR member data with RarOptions.decompressor set to 'unar'"

_USE_UNRAR = "Set RarOptions.decompressor to 'unrar' to read it with RARLAB unrar."

REFUSE_FOUND_BY_SALVAGE = (
    "salvage mode found this member past damage, and unar names a member by its own "
    "index in the original archive, where it reads no member past the damage. "
    + _USE_UNRAR
)
REFUSE_RAR4_ENCRYPTED = (
    "unar 1.10 returns no data, and reports success, for encrypted RAR 2.x-4.x data "
    "even with the right password. " + _USE_UNRAR
)
REFUSE_RAR4_AFTER_ENCRYPTED = (
    "This member continues a solid stream that holds encrypted data, and unar 1.10 "
    "returns no data, and reports success, for encrypted RAR 2.x-4.x data even with "
    "the right password. " + _USE_UNRAR
)
REFUSE_NON_ASCII_PASSWORD = (
    "unar 1.10 does not decrypt with a password that is not ASCII. " + _USE_UNRAR
)
REFUSE_HEADER_ENCRYPTED_VOLUMES = (
    "unar 1.10.8 returns no data, and reports success, for a multi-volume RAR5 set "
    "with encrypted headers, even with the right password. " + _USE_UNRAR
)
REFUSE_RAR15 = (
    "unar 1.10 returns no data, and reports success, for a member compressed with the "
    "RAR 1.5 algorithm. " + _USE_UNRAR
)
# Worded for the member, not for ``unar``: the bounds were measured on ``unrar``
# 7.00 only, and refusing on them is the conservative direction for ``unar`` too.
# Same words as ``RarReader._unknown_compression_error``.
REFUSE_UNKNOWN_COMPRESSION = (
    "it is compressed with {version}, which neither RAR decompressor archivey runs "
    'is known to decode (unrar 7.00 reports "Unknown method"), so switching '
    "decompressors does not help; it may need a newer version of RAR."
)
REFUSE_RAR5_SOLID_AFTER_EMPTY = (
    "unar 1.10 crashes, or reports success with no data, on a RAR5 solid archive when a "
    "member with data follows an empty file, a directory or a junction. " + _USE_UNRAR
)


# The most entries one solid pass names on the ``unar`` command line. The bound that
# applies is ``ARG_MAX``, which covers argv and the environment together: 256 KiB on
# older macOS, 1 MiB on current macOS, 2 MiB on Linux. 4000 indexes of up to six
# digits cost under 60 KB, counting each string's terminator and its argv pointer,
# which leaves most of the smallest of those for the environment, the fixed argv and
# a long archive path. ``unar`` is not packaged for Windows, so its 32 767-character
# command line is not the constraint. Only a pass with a refused member names entries
# at all; the cap is in the ``format-rar`` spec and in ``docs/formats.md``.
MAX_SELECTED_ENTRIES = 4000

REFUSE_TOO_MANY_SELECTED = (
    f"this archive has a member that unar cannot read, so a single unar run must name "
    f"each readable member, and it can name at most {MAX_SELECTED_ENTRIES}. Open this "
    "member on its own instead. " + _USE_UNRAR
)


def unar_entry_index(archive: RarArchive) -> dict[int, int]:
    """``id(member info)`` to its ``unar -i`` index."""
    return {id(info): index for index, info in enumerate(archive.members)}


def _carries_no_data(info: RarMemberInfo) -> bool:
    """A directory or a RAR5 redirect: the entry has a header and no data to decode.

    A RAR3 symlink is not one of these: its target is stored as compressed data.
    """
    return info.is_directory or info.file_redir is not None or info.is_hardlink_or_copy


def _carries_no_solid_data(info: RarMemberInfo) -> bool:
    """An entry with no data to decode: :func:`_carries_no_data`, or an empty file.

    :func:`_rar5_solid_after_empty` refuses, under ``unar``, the members with data
    that follow one in a RAR5 solid archive, after it has skipped the redirects of a
    measured type (:func:`_measured_redirect`). Unlike :func:`uses_no_dictionary`, this
    check ignores the dictionary an empty compressed member declares.
    """
    return _carries_no_data(info) or info.file_size == 0


def uses_no_dictionary(info: RarMemberInfo) -> bool:
    """Whether decoding this entry leaves the dictionary untouched, for both programs.

    An entry with no data decodes nothing, and a stored member is copied. The
    ``file_size`` a hardlink, copy or redirect declares is not decoded, so it must
    not count. An empty compressed member still counts: its declared dictionary may
    start a stream.
    """
    return _carries_no_data(info) or info.is_stored


def restarts_decoder(info: RarMemberInfo) -> bool:
    """Whether a solid decode starts fresh at this entry, so that no member from it on
    needs one before it: compressed data with a clear solid flag.

    An entry that uses no dictionary restarts nothing, whatever its flag is. ``rar``
    leaves the flag of a stored file clear after compressed ones (``rar a -se
    -ms<ext>``), and a compressed member after it may still continue the stream.
    """
    return not info.file_solid and not uses_no_dictionary(info)


def walk_solid_start(info: RarMemberInfo, *, damaged: bool) -> tuple[bool, bool]:
    """``(starts, restarts)`` for a file the header walk reads after damage in a solid
    archive (``RarMemberInfo.after_damaged_header``).

    ``starts``: its own solid flag is clear, so nothing before it reaches its data.
    ``restarts``: it restarts the decoder too (:func:`restarts_decoder`), so nothing
    before it reaches the members after it, and the walk's mark ends there. Both are
    false for a directory, for a RAR 1.3-1.5 member (``UNP_VER`` 15 or lower), which
    never sets the flag (``rar.parser._settle_rar15_solid``), and for a ``damaged``
    header (one that failed its CRC): its flag may be the damaged byte.
    """
    version = info.extract_version
    if (
        damaged
        or info.file_solid
        or info.is_directory
        or (version is not None and version <= 15)
    ):
        return False, False
    return True, restarts_decoder(info)


def unar_emitted_size(info: RarMemberInfo) -> int:
    """Bytes ``unar -o -`` writes for this entry in an all-entries run."""
    if _carries_no_data(info):
        return 0
    return info.file_size


def _emits_unknown_size(info: RarMemberInfo) -> bool:
    """Whether ``unar`` writes data of a length no header gives for this entry.

    A RAR5 entry whose size stays unknown on every part (``size_unknown`` after the
    parse) holds a placeholder there. It has no offset of its own in a run, and the
    entries after it are placed once its size is known (:func:`_place_entries`).
    """
    return info.size_unknown and not _carries_no_data(info)


def _place_entries(
    entries: list[RarMemberInfo],
) -> tuple[dict[int, int], dict[int, int], list[RarMemberInfo]]:
    """Where each entry's bytes start in a run that writes ``entries`` in order.

    Returns the known part of each offset, how many entries of unknown size
    (:func:`_emits_unknown_size`) come before it, and those entries in run order.
    The offset is the known part plus the sizes of that many leading entries of the
    list, which the reader learns by reading each on its own. An entry of unknown
    size gets no offset. Linear in the entries: a count, not a tuple, per entry.
    """
    offsets: dict[int, int] = {}
    before: dict[int, int] = {}
    unknown: list[RarMemberInfo] = []
    position = 0
    for info in entries:
        if _emits_unknown_size(info):
            unknown.append(info)
            continue
        offsets[id(info)] = position
        if unknown:
            before[id(info)] = len(unknown)
        position += unar_emitted_size(info)
    return offsets, before, unknown


def unar_pipe_offsets(archive: RarArchive) -> dict[int, int]:
    """``id(member info)`` to where its bytes start in an all-entries ``unar`` run.

    An entry of unknown size has none, and the offsets after it leave its bytes out
    (:func:`_place_entries`).
    """
    return _place_entries(list(archive.members))[0]


def unar_dictionary_costs(archive: RarArchive) -> list[tuple[int, int]]:
    """The dictionary bytes ``unar`` allocates to decode each member, in archive order.

    Measured with ``unar`` 1.10.1: it maps the declared dictionary when it starts a
    stream and writes to every page of it, whatever the member's size. A 64 KiB
    member declaring 1 GiB peaks at about 1 GiB resident, and a solid pair of 64 KiB
    members declaring 4 GiB at about 4 GiB. The count is the declared size. It is not
    capped at the data, which is where the ``unrar`` rule differs.

    In a solid archive ``unar`` keeps one dictionary for a solid stream, which starts
    at a compressed member without the solid flag. The count for a member is the
    largest dictionary declared in its stream up to and including it. Measured, only
    the first member's declaration is allocated, so the largest is an upper bound. A
    member that starts a new stream does not pay for the one before it: reading it
    alone stayed near 20 MiB after a 1 GiB stream ahead of it. A stored member, a
    directory and a redirect use no dictionary (:func:`uses_no_dictionary`), so they
    count 0 and neither start nor end a stream. For a stored member of a solid
    archive that is measured too: ``unar -i`` read a stored 64 KiB member behind a
    300 MB member declaring 1 GiB at 41 MiB resident, where reading the 300 MB
    member took 1044 MiB. ``unar`` does not decode the stream ahead of it.

    Each entry is ``(count, declarer)``: the bytes, and the archive index of the
    member whose header declared that dictionary, or -1 for a count of 0.
    """
    costs: list[tuple[int, int]] = []
    stream = 0
    declarer = -1
    for index, info in enumerate(archive.members):
        if uses_no_dictionary(info):
            costs.append((0, -1))
            continue
        if not info.file_solid:
            stream, declarer = 0, -1
        if info.dictionary_size > stream or declarer < 0:
            stream, declarer = info.dictionary_size, index
        costs.append((stream, declarer))
    return costs


def _rar5_solid_after_empty(archive: RarArchive) -> set[int]:
    """``id``s of RAR5 solid members that ``unar`` 1.10 does not decode.

    Measured with ``unar`` 1.10.1 (SIGSEGV) and XADMaster 1.10.8 (exit 0, no data): a
    member with data that comes after an empty file or a directory in a RAR5 solid
    archive. An empty entry *last* is harmless, and so is anything before it. A
    redirect of a measured type (:func:`_measured_redirect`) does not count. Any other
    redirect counts, and so the gate refuses rather than guesses. RAR3/4 solid archives
    decoded correctly in every shape measured, so they are not refused; the size and
    digest check on every member is the net there.
    """
    if archive.version != 5 or not archive.is_solid:
        return set()
    refused: set[int] = set()
    seen_empty = False
    for info in archive.members:
        if _measured_redirect(info):
            continue
        if seen_empty and not _carries_no_solid_data(info):
            refused.add(id(info))
        if _carries_no_solid_data(info):
            seen_empty = True
    return refused


# RAR5 redirect types that XADMaster 1.10.8 decodes the members after exactly, in a
# solid archive: Unix symlink (1), Windows symlink (2), hard link (4), file copy (5),
# and 6, a type no RAR version writes. Measured on ``links_before_data_solid__.rar``
# (1, 4, 5), ``winlinks_solid__.rar`` (2) and ``redirect_unknown_solid__.rar`` (6).
# A junction (3) is written only on Windows, and no fixture has data after one.
_MEASURED_REDIRECT_TYPES = frozenset({1, 2, 4, 5, 6})


def _measured_redirect(info: RarMemberInfo) -> bool:
    """A redirect (hard links and file copies are redirect types too) of a type in
    :data:`_MEASURED_REDIRECT_TYPES`."""
    return (
        info.file_redir is not None and info.file_redir[0] in _MEASURED_REDIRECT_TYPES
    )


def _rar4_solid_after_encrypted(archive: RarArchive) -> set[int]:
    """``id``s of RAR 2.x-4.x members whose solid stream holds encrypted data before them.

    To decode such a member, ``unar`` decodes the solid stream from its start, and
    that includes the encrypted data it returns nothing for. The streams are the ones
    :func:`unar_dictionary_costs` walks: a member that uses the dictionary without the
    solid flag starts one, and a stored member or an entry without data neither starts
    nor continues one. An encrypted member is refused on its own already.
    """
    if archive.version == 5:
        return set()
    refused: set[int] = set()
    tainted = False
    for info in archive.members:
        if uses_no_dictionary(info):
            continue
        if not info.file_solid:
            tainted = False
        if _needs_password(archive, info):
            tainted = True
        elif tainted:
            refused.add(id(info))
    return refused


@dataclass(frozen=True)
class SolidAfterUndecodable:
    """Why a member after one that no program can decode is not decoded.

    ``blocker`` is that member. ``same_stream`` says whether the
    member shares its solid stream, so that no decoder can rebuild the window it
    needs; when ``False``, only ``unrar``'s masked read is blocked
    (:func:`solid_after_undecodable`).
    """

    blocker: RarMemberInfo
    same_stream: bool


def solid_after_undecodable(
    archive: RarArchive,
) -> dict[int, SolidAfterUndecodable]:
    """``id``s of the payload members that a member ahead of them that no program can
    decode keeps from being decoded, each mapped to why.

    That member is one of an unknown compression version, or one whose encryption record
    is damaged (:attr:`RarMemberInfo.encryption_damaged`). ``unrar`` stops at the second
    too, whatever the password: 7.00 exits 11 and 7.23 exits 2. What follows is written
    for the first, and holds for both.

    No decoder archivey runs decodes that member
    (:meth:`RarMemberInfo.unknown_compression_version`), so no decoder rebuilds the
    window a later member of **its solid stream** needs (``same_stream``). The streams
    are the ones :func:`unar_dictionary_costs` walks, by each member's solid flag, so
    this part does not depend on the archive's solid bit. That much holds for both
    programs, and it is all ``unar`` is refused: it addresses an entry by index and
    does not decode the stream ahead of a member that starts a new one. Measured
    with ``unar`` 1.10.1 on ``solid_groups__.rar`` (``rar -s2``) with ``a.txt``'s data
    garbled: ``b.txt`` fails and ``c.txt`` and ``d.txt`` read whole.

    ``unrar`` 7.00 is blocked further. It reports "Unknown method" and stops, so
    ``unrar p`` writes nothing for any later member, and a read addressed with an
    include mask (``-n``, as archivey addresses a member) decodes a solid archive from
    its start. So in an archive whose main header has the solid bit, every payload
    member after the first unknown-version one fails under ``unrar``, even one in a
    later solid group (``same_stream`` ``False``). The archive bit is the gate
    because ``unrar`` keys that on it, not on the members' flags: on the same
    archive with the bit cleared, ``unrar p -n./c.txt`` reads ``c.txt``. Only a
    file name given as an argument, which archivey does not use, skips to the group.

    A member a program does not decode (stored and read by archivey itself) is not
    affected, so callers check this only on the way to a program.
    """
    blocked: dict[int, SolidAfterUndecodable] = {}
    first: RarMemberInfo | None = None
    in_stream: RarMemberInfo | None = None
    for info in archive.members:
        # Every member, as ``unar_dictionary_costs`` walks them: a compressed RAR
        # 2.x-4.x symlink is no payload file but stores its target as compressed data,
        # so it starts, continues or blocks a stream like any other. A stored member
        # neither starts nor continues one; only ``unrar``'s masked read reaches it.
        decoded = not uses_no_dictionary(info)
        if decoded and not info.file_solid:
            in_stream = None
        # Only payload members are read, so only they are recorded.
        if info.is_payload_file():
            if decoded and in_stream is not None:
                blocked[id(info)] = SolidAfterUndecodable(in_stream, same_stream=True)
            elif first is not None and archive.is_solid:
                blocked[id(info)] = SolidAfterUndecodable(first, same_stream=False)
        if decoded and (
            info.unknown_compression_version() is not None
            or (info.encryption_damaged and info.compress_size)
        ):
            # Refused on its own first; recorded as the blocker of what follows.
            first = first or info
            in_stream = in_stream or info
    return blocked


def solid_after_undecodable_reason(block: SolidAfterUndecodable) -> str:
    """Why a member that ``block`` names cannot be decoded.

    For a member of the blocker's own solid stream it is worded like
    :data:`REFUSE_UNKNOWN_COMPRESSION`, for the same reason: the bound is the
    decoder's, not one program's. For a member of a later stream the bound is how
    archivey runs ``unrar``, and the text says so. The reader's refusal uses it too.
    """
    blocker = block.blocker
    if blocker.encryption_damaged:
        damage = "the encryption record in that member's header is damaged"
        if block.same_stream:
            return (
                f"it comes after {quoted(blocker.filename)} in its solid stream, and "
                f"decoding it means decrypting that member first, but {damage}."
            )
        return (
            f"it comes after {quoted(blocker.filename)} in this solid archive, which "
            f"unrar decodes from its start, and {damage}."
        )
    version = blocker.unknown_compression_version()
    assert version is not None
    if block.same_stream:
        return (
            f"it comes after {quoted(blocker.filename)} in its solid stream, and "
            f"decoding it means decoding that member first. That member is "
            f"compressed with {version}, which neither RAR decompressor archivey "
            'runs is known to decode (unrar 7.00 reports "Unknown method" and stops '
            "there), so switching decompressors does not help; it may need a newer "
            "version of RAR."
        )
    return (
        f"it comes after {quoted(blocker.filename)} in this solid archive, which is "
        f"compressed with {version}. This member is not in that member's solid "
        "stream and does not need it decoded, but archivey asks unrar for one member "
        "through an "
        "include mask, and unrar then decodes the solid archive from its start and "
        'stops at that member ("Unknown method"). unar reads it: set '
        "RarOptions.decompressor to 'unar'."
    )


def _needs_password(archive: RarArchive, info: RarMemberInfo) -> bool:
    return archive.has_header_encryption or info.is_encrypted or info.encryption_unknown


def _rar4_encrypted(archive: RarArchive, info: RarMemberInfo) -> bool:
    return archive.version != 5 and _needs_password(archive, info)


def _archive_refusal(archive: RarArchive) -> str | None:
    """Why no solid pass over this archive can use ``unar``, or ``None``.

    An encrypted member of a RAR 2.x-4.x archive refuses only itself and the members
    its solid stream carries into (``member_refusal``): the pass leaves them out of its
    run and serves the rest. Encrypted headers hide every member, so they refuse the
    whole pass.
    """
    if archive.version != 5 and archive.has_header_encryption:
        return REFUSE_RAR4_ENCRYPTED
    # Measured on the Homebrew bottle (XADMaster 1.10.8) with ``tinyvol_hp``: no data,
    # exit 0. Debian's 1.10.1 reads the same set; the version is not told apart.
    if archive.version == 5 and archive.has_header_encryption and archive.is_volume:
        return REFUSE_HEADER_ENCRYPTED_VOLUMES
    return None


class UnarRarPolicy:
    """The refusals and pipe layout for one parsed archive, computed once."""

    def __init__(self, archive: RarArchive) -> None:
        self._archive = archive
        self._index = unar_entry_index(archive)
        self._solid_after_empty = _rar5_solid_after_empty(archive)
        self._solid_after_encrypted = _rar4_solid_after_encrypted(archive)
        # Only the blocker's own stream: ``unar`` reads a later one (see the function).
        self._solid_after_undecodable = {
            key: block
            for key, block in solid_after_undecodable(archive).items()
            if block.same_stream
        }
        self._archive_refusal = _archive_refusal(archive)
        self._pass_refusals: dict[int, str] = {}
        self._pass_indexes: list[int] | None = None
        self._pass_offsets: dict[int, int] = {}
        self._pass_unknown_before: dict[int, int] = {}
        self._pass_unknown: list[RarMemberInfo] = []
        # ``id`` of each entry a run that names entries (``_pass_indexes``) holds,
        # placed or not (``unar_pipe_offsets``).
        self._pass_selected: set[int] = set()
        if self._archive_refusal is None:
            self._plan_solid_pass()

    def _plan_solid_pass(self) -> None:
        """Choose the one ``unar`` run a solid pass reads, and where each member lands.

        With nothing refused, the run selects every entry and the offsets follow
        :func:`unar_emitted_size`. With a refused member, the run names only the
        readable payload members by index. The refused member must stay out of the run,
        not only out of the demux: ``unar`` 1.10.1 crashes on it, and the crash loses
        output of *earlier* members that ``unar`` had buffered but not yet written.
        """
        # A row salvage found is not in the run: the pass serves it on its own,
        # where ``member_refusal`` refuses it. Leaving it out keeps the run the
        # default walk's listing gets, every entry selected included.
        walked = list(walked_members(self._archive.members))
        payload = [info for info in walked if info.is_payload_file()]
        for info in payload:
            reason = self.member_refusal(info)
            if reason is not None:
                self._pass_refusals[id(info)] = reason
        if not self._pass_refusals:
            self._pass_offsets, self._pass_unknown_before, self._pass_unknown = (
                _place_entries(walked)
            )
            return
        selected: list[RarMemberInfo] = []
        for info in payload:
            if id(info) in self._pass_refusals:
                continue
            if len(selected) == MAX_SELECTED_ENTRIES:
                self._pass_refusals[id(info)] = REFUSE_TOO_MANY_SELECTED
                continue
            selected.append(info)
        self._pass_selected = {id(info) for info in selected}
        # Each selected member is a payload file: it writes ``file_size`` bytes.
        self._pass_offsets, self._pass_unknown_before, self._pass_unknown = (
            _place_entries(selected)
        )
        self._pass_indexes = [self._index[id(info)] for info in selected]

    def entry_index(self, info: RarMemberInfo) -> int:
        return self._index[id(info)]

    def member_refusal(self, info: RarMemberInfo) -> str | None:
        """Why ``unar`` must not read this member on its own, or ``None``."""
        if info.found is not None:
            # A synthetic archive of the member would do, but unar is only ever
            # handed the original archive; unrar reads such a member.
            return REFUSE_FOUND_BY_SALVAGE
        version = info.unknown_compression_version()
        if version is not None:
            return REFUSE_UNKNOWN_COMPRESSION.format(version=version)
        block = self._solid_after_undecodable.get(id(info))
        if block is not None:
            return solid_after_undecodable_reason(block)
        if _rar4_encrypted(self._archive, info):
            return REFUSE_RAR4_ENCRYPTED
        if id(info) in self._solid_after_encrypted:
            return REFUSE_RAR4_AFTER_ENCRYPTED
        if self._archive_refusal == REFUSE_HEADER_ENCRYPTED_VOLUMES:
            return self._archive_refusal
        if (
            info.extract_version is not None
            and info.extract_version < _FIRST_UNAR_SAFE_EXTRACT_VERSION
            and not info.is_stored
        ):
            return REFUSE_RAR15
        if id(info) in self._solid_after_empty:
            return REFUSE_RAR5_SOLID_AFTER_EMPTY
        return None

    @property
    def solid_pass_indexes(self) -> list[int] | None:
        """The ``unar -i`` selection for a solid pass; ``None`` selects every entry."""
        return self._pass_indexes

    def solid_pass_refusal(self, info: RarMemberInfo) -> str | None:
        """Why this payload member cannot come out of the solid pass's run, or ``None``.

        The archive's refusal when there is one (encrypted RAR 2.x-4.x headers);
        otherwise what ``_plan_solid_pass`` recorded for the member: its
        ``member_refusal``, or the cap on how many entries one run may name.
        """
        if self._archive_refusal is not None:
            return self._archive_refusal
        return self._pass_refusals.get(id(info))

    def solid_pass_emits_data(self) -> bool:
        """Whether the solid pass's run writes at least one byte when it decrypts.

        Asked only of a planned run: with an archive refusal nothing is planned, and
        ``_pass_indexes`` is ``None`` for that reason rather than "every entry".
        """
        assert self._archive_refusal is None
        if self._pass_indexes is not None:
            return any(
                info.file_size > 0
                for info in self._archive.members
                if id(info) in self._pass_selected
            )
        return any(
            unar_emitted_size(info) > 0
            for info in walked_members(self._archive.members)
        )

    def solid_pass_needs_password(self) -> bool:
        """Whether the solid pass's run holds encrypted data.

        A RAR 2.x-4.x archive with encrypted members can still have a run that holds
        none: the pass leaves them out (``member_refusal``). This asks the definite
        question, not ``_needs_password``: a member whose header stopped before
        encryption could be ruled out (``encryption_unknown``) says nothing about the
        run, and counting it would call an empty run of a plaintext archive a wrong
        password. Asked only of a planned run, as ``solid_pass_emits_data`` is.
        """
        assert self._archive_refusal is None
        if self._archive.has_header_encryption:
            return True
        return any(
            info.is_encrypted
            for info in (
                walked_members(self._archive.members)
                if self._pass_indexes is None
                else self._archive.members
            )
            if self._pass_indexes is None or id(info) in self._pass_selected
        )

    def solid_pass_offset(self, info: RarMemberInfo) -> int | None:
        """Where this readable payload member starts in the solid pass's run, less
        the bytes of the earlier members of unknown size
        (:meth:`solid_pass_unknown_before`).

        ``None`` for a member of unknown size: the pass reads it on its own.
        """
        return self._pass_offsets.get(id(info))

    def solid_pass_unknown_before(self, info: RarMemberInfo) -> int:
        """How many members of unknown size have bytes before ``info``'s in the run:
        the first that many of :attr:`solid_pass_unknown`."""
        return self._pass_unknown_before.get(id(info), 0)

    @property
    def solid_pass_unknown(self) -> list[RarMemberInfo]:
        """The run's members of unknown size, in run order."""
        return self._pass_unknown
