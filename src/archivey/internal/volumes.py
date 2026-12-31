"""Turn what the caller passed to ``open_archive`` into one :class:`ArchiveSource`.

:func:`resolve_source` is the entry point; ``core`` and ``detection`` call it. A path,
a stream, an ``fsspec`` ``OpenFile`` or a list of volumes all come out as one source:

1. A list of two or more volumes is read back to back through a
   :class:`ConcatenatedFile`. When every part has a name (a path or an ``OpenFile``),
   the names are checked first (:func:`_validate_volume_sequence_bases`,
   :func:`_validate_byte_slice_completeness`). A one-element list is resolved
   as a single source.
2. A single path may be one part of a set. Discovery
   (:func:`discover_volume_siblings`) finds the other parts beside it from the four
   naming schemes below, Info-ZIP's ``zip -s`` names (:func:`_spanned_zip_set`) and
   ARJ's (:func:`_arj_set`), or from the names a cabinet's header gives for its
   neighbours (:func:`_cab_set`). Numbered parts (``x.7z.001``) and split parts
   (``x.tar.gz.part01``) are raw byte slices, so they are joined, whatever format the
   joined file turns out to be; so are a ``zip -s`` set's parts, whose offsets the ZIP
   parser moves into the join, and an ARJ or CAB set's, whose reader goes from one
   volume's end to the next one's start. A RAR set keeps the path of the first volume
   present, because unrar walks the set on disk itself. The RAR backend also uses the
   RAR naming helpers here. An ``OpenFile`` is never searched: a remote set is passed as
   a list (maintainer ruling, 2026-11-11; :data:`REMOTE_VOLUMES_AS_LIST`).
3. Anything else is one source: a path is read as the one file it names, an
   ``OpenFile`` is read by range (or through fsspec's decompression when it has a
   ``compression``), and a binary stream is wrapped as it is.
"""

from __future__ import annotations

import errno
import io
import os
import re
import stat
import struct
import sys
from bisect import bisect_right
from collections import Counter, OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath
from typing import (
    TYPE_CHECKING,
    BinaryIO,
    NamedTuple,
    NoReturn,
    TypeAlias,
    TypeGuard,
    cast,
)

from archivey.exceptions import (
    OpenError,
    ResourceUnavailableError,
    StreamNotSeekableError,
    TruncatedError,
    UnsupportedFeatureError,
    _UsageValueError,
)
from archivey.internal.arg_checks import (
    check_path_not_empty,
    raise_if_text_stream,
    refuse_url_string,
    reject_source,
)
from archivey.internal.caller_stop import archiveys_own
from archivey.internal.logs import detection as logger
from archivey.internal.overrides import override
from archivey.internal.read_progress import LocalPartsReporter, SourceReadReporter
from archivey.internal.remote import (
    DEFAULT_MAX_READ_THROUGH,
    FsspecDecompressed,
    RangeSource,
    WindowPool,
    is_open_file,
    open_decompressed,
    open_file_compression,
    open_file_name,
)
from archivey.internal.source import (
    ArchiveSource,
    absolute_path,
    report_parts,
    seek_is_expensive,
)
from archivey.internal.streams.archive_stream import raise_if_closed_source
from archivey.internal.streams.streamtools import (
    is_seekable,
    is_stream,
    readinto_via_read,
    resolve_seek,
    source_name,
)
from archivey.internal.streams.streamtools.binaryio import (
    ask_resume_offset,
    read_blocking,
)
from archivey.terminal import display_path

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer
    from fsspec.core import OpenFile

    from archivey.internal.backends.tar.multivolume import StitchedTar
    from archivey.types import OnSourceRead

if TYPE_CHECKING:
    # An ``fsspec.core.OpenFile`` is a source too; fsspec is never imported at run
    # time, so the run-time alias leaves it out (it only matters to a type checker).
    SourceItem: TypeAlias = str | Path | BinaryIO | OpenFile
else:
    SourceItem = str | Path | BinaryIO
SourceSequence = Sequence[SourceItem]

# 7-Zip's ``-v`` writes ``name.7z.001``/``name.zip.001`` — in both cases a *raw byte
# split* of one finished archive, so the parts concatenate back into the original and
# one pattern serves both. An SFX module replaces the archive extension with ``.exe``
# (``7z a -sfx … -v`` → ``vol.exe.001`` … ``.00N``); the stub ``vol.exe`` has no
# ``.NNN`` suffix and is not a sibling. After detection misses, ``open_archive``
# follows that stub to the split first volume beside it (``first_volume_for_stub``).
# ``.sfx`` is not in this pattern: 7-Zip does not emit
# ``name.sfx.001``, and arbitrary ``name.foo.001`` is not a 7-Zip split. Info-ZIP's
# ``name.z01 … name.zip`` deliberately does not match this pattern: that is a true
# spanned set addressed by (disk, offset), found by ``_spanned_zip_set`` instead.
# ``name.z01`` does match the broad old-scheme RAR shape below, and what keeps it out
# of a RAR set there is stated beside that pattern.
#
# **Three digits minimum, not one or more.** 7-Zip numbers from ``.001`` and widens past
# part 999, so nothing it emits needs fewer. Accepting one or two would swallow
# ``name.zip.1`` / ``name.zip.2`` — what wget and naive rotation produce for two
# downloads of the *same* file — and concatenate two independent complete archives,
# handing back the wrong file's contents with no error. The completeness check cannot
# catch it either: ``[1, 2]`` is exactly ``1..N``. ``.exe`` is format-agnostic (7-Zip
# writes it for a 7z or ZIP payload), so this pattern is not kept in step with
# ``is_zip_split_segment_name`` (still ``zip\.[0-9]{3,}`` / ``.zNN``). A lone later
# numbered part (``.7z.002`` / ``.zip.002`` / ``.exe.002``) is refused at
# ``open_archive`` as an incomplete set, naming the missing parts; a lone first part
# (``.001``) is read as the start of the cut file. A lone Info-ZIP ``.zNN`` is refused
# there too, by ``is_zip_split_segment_name``.
#
# The part number is capped at 999 999 parts, which no real set comes near. The cap is
# on the value, not the width: leading zeros are matched outside the ``part`` group, so
# ``split -d -a 7`` output (``big.zip.0000001``) is still a set while ``a.zip.9999999``
# is not a part name. The captured group is at most six digits whatever the name, which
# keeps a part number read from a name small and keeps ``int()`` safe. A name from a
# directory listing is bounded by the filesystem's name limit, but a stream's ``name``
# and a path in an explicit sequence are checked before any file is opened, and Python
# refuses to parse an integer past ``sys.get_int_max_str_digits()`` digits (4300 by
# default) with a bare ``ValueError``. A larger number is not a part number, so the
# lone-part refusal below does not apply: a ``.7z`` or ``.exe`` name goes to ordinary
# detection, while a ``.zip`` name still matches the uncapped
# ``is_zip_split_segment_name`` and is refused as a lone ZIP part. The ``.partN``
# pattern below has the same cap for the same reason. The largest part the six-digit
# ``part`` groups below can hold.
_MAX_VOLUME_PART = 999_999
# This pattern and ``_RAR_PART_RE`` end in ``\Z``, not ``$``: ``$`` also matches before
# a final newline, which would read ``name.7z.001\n`` as a volume name. Digits are
# ``[0-9]``, not ``\d``: on a ``str`` pattern ``\d`` matches any Unicode digit, so
# ``0.7z.\u066000`` (an Arabic-Indic zero, then two ASCII zeros) would be a numbered
# part (``\d{3,6}`` takes all three) *and* an old-scheme RAR continuation (its
# ``[^.0-9]`` takes the Arabic-Indic zero as the letter), so the schemes would
# overlap. ``re.ASCII`` does the same for ``re.IGNORECASE``, which otherwise folds
# ``\u0131`` and ``\u0130`` into ``i`` and ``\u017f`` into ``s`` and so would read
# ``x.z\u0131p.001`` as a ZIP volume.
_NUMBERED_VOLUME_RE = re.compile(
    r"^(?P<base>.+\.(?:7z|zip|exe))\.0*(?P<part>[0-9]{3,6})\Z", re.IGNORECASE | re.ASCII
)
# WinRAR ``-v`` writes ``name.partN.rar``. An SFX first volume keeps the ``partN``
# marker and changes only the last extension: ``name.part1.sfx`` (Linux rar) or
# ``name.part1.exe`` (Windows), with later volumes still ``.partN.rar``. The stem
# before ``.part`` is the set's base, so mixed extensions on one stem are one set.
_RAR_PART_RE = re.compile(
    r"^(?P<base>.+)\.part0*(?P<part>[0-9]{1,6})\.(?:rar|sfx|exe)\Z",
    re.IGNORECASE | re.ASCII,
)
# Any old-scheme continuation name. WinRAR and unrar go ``.rar``, ``.r00`` … ``.r99``,
# then ``.s00`` … ``.z99`` and on past ``z`` (``.{00``, ``.|00`` …): the next name adds
# one to the letter's character code (:func:`next_rar_volume_name`).
#
# The shape is deliberately broad. It also matches Info-ZIP's ``backup.z01`` and
# unrelated extensions such as ``cert.p12`` or ``image.e01``, so it only makes a name
# a candidate, and two guards in discovery decide. First, volume 1 (``<base>.rar`` /
# ``.exe`` / ``.sfx``) must sit beside the name: an Info-ZIP spanned set has none, so
# ``backup.z01`` is not a RAR volume (discovery has already tried it as a ``zip -s``
# part, :func:`_spanned_zip_set`). Second, the walk of the names unrar would look for
# from volume 1 must reach the name, so ``notes.a01`` beside ``notes.rar`` is not a
# volume either. The cost of the breadth: opening a name of this shape pays one
# directory listing, where the fast reject in ``discover_volume_siblings`` turns other
# names away before any filesystem call. The explicit-sequence check classifies
# old-scheme parts with this same pattern, so it reads the base discovery groups on. It
# has neither guard, though, so there the breadth costs a false refusal: a stray of this
# shape (``readme.p12``, ``notes.e01``) in an explicit sequence counts as an old-scheme
# part, so beside parts of another scheme or another base the check refuses the sequence
# as two sets. No narrower pattern is sound. The name alone cannot tell ``beta.s00``
# from ``readme.p12``, and the walk can reach any letter before ``_MAX_VOLUME_PART``
# stops it. ``\Z``, not ``$``: ``$`` also matches before a final newline.
_OLD_RAR_CONTINUATION_RE = re.compile(r"^(?P<base>.+)\.[^.0-9][0-9]{2}\Z")
_OLD_RAR_EXT_RE = re.compile(r"(?P<letter>[^.0-9])(?P<num>[0-9]{2})")

# A file cut into pieces by a splitter that knows nothing of its format:
# ``split -b 18M -d --numeric-suffixes=1 lean.tar.gz lean.tar.gz.part`` writes
# ``lean.tar.gz.part01`` … ``.part14``, and download sites publish large files that
# way. Like the numbered scheme the parts are raw byte slices of one file, so they are
# joined, and the joined bytes are that file whatever its format. The set is read
# under its base (``lean.tar.gz``), the name of the file that was cut, so detection
# and a single-file member's name see the real extension (:func:`_joined_name`).
# Unlike the numbered scheme the base may end in any extension, because the word
# ``part`` already says the name is a part, and one digit is enough (``.part1``):
# what rotates or re-downloads a file writes ``.1``, ``.2``, never ``.partN``. The
# marker must end the name, which keeps it apart from WinRAR's ``name.partN.rar``
# above. Capped and anchored like the others.
_SPLIT_PART_RE = re.compile(
    r"^(?P<base>.+)\.part0*(?P<part>[0-9]{1,6})\Z", re.IGNORECASE | re.ASCII
)

# The four volume naming schemes, each with a ``base`` group. Every branch of
# ``discover_volume_siblings`` groups candidates on ``base.lower()``, so an explicit
# sequence is held to the same grouping in all four.
_NUMBERED_SCHEME, _RAR_PART_SCHEME, _OLD_RAR_SCHEME, _SPLIT_PART_SCHEME = range(4)
_VOLUME_SCHEMES = (
    _NUMBERED_VOLUME_RE,
    _RAR_PART_RE,
    _OLD_RAR_CONTINUATION_RE,
    _SPLIT_PART_RE,
)
# The schemes whose parts are byte slices of one file, joined back to back. RAR
# volumes are self-describing, and the RAR backend reads them itself.
_BYTE_SLICE_SCHEMES = (_NUMBERED_SCHEME, _SPLIT_PART_SCHEME)
# Each entry describes the shape a name matched, not what the file is: the third
# also matches ``notes.e01``, so it must not claim ``.r00``.
_SCHEME_NAMES = (
    "name.EXT.NNN",
    "name.partN.rar",
    "name.xNN (the old RAR scheme's shape: .r00, .s01, ...)",
    "name.EXT.partN",
)


# Info-ZIP's and WinZip's ``zip -s`` spanned set: ``name.z01`` … ``name.z99``, then
# ``name.z100`` and on, and last ``name.zip``, which holds the directory. Unlike the
# numbered scheme these are not byte slices: every offset counts from the start of
# its own part, so the ZIP parser maps each (disk, offset) pair into the join
# (``zip.parser.read_end_record``). The two-digit names also have the old RAR
# scheme's shape; a name is read as a ZIP part only when a ``name.zip`` whose end
# record names a spanned set sits beside it (:func:`_spanned_zip_set`), and a RAR
# set that reaches ``.z01`` has a ``name.rar`` and no such ``name.zip``. The part
# number is capped like the others (``_MAX_VOLUME_PART``).
_SPANNED_ZIP_PART_RE = re.compile(
    r"^(?P<base>.+)\.(?P<letter>z)(?P<part>[0-9]{2,6})\Z", re.IGNORECASE | re.ASCII
)


# ARJ's volumes: ``name.arj``, ``name.a01`` … ``name.a99``, then ``name.100`` to
# ``name.999`` (measured with arj 3.10). The names have the old RAR scheme's shape, or
# any numbered file's; :func:`_arj_set` reads one as a volume only when it starts as an
# ARJ archive does.
_ARJ_VOLUME_RE = re.compile(
    r"^(?P<base>.+)\.(?P<ext>arj|a(?!00)[0-9]{2}|[1-9][0-9]{2})\Z",
    re.IGNORECASE | re.ASCII,
)


def _volume_scheme_and_base(name: str) -> tuple[int, str] | None:
    """Classify a name carrying a part marker, with the base its scheme reads.

    ``None`` for a name no scheme claims, which includes an old-scheme volume 1.
    That one has no part marker; callers test its suffix themselves.

    The schemes cannot overlap, so their order does not matter. Each pattern's
    trailing anchor rules out the others: a numbered name's last extension is all
    digits, ``_RAR_PART_RE`` requires a final ``.rar`` / ``.sfx`` / ``.exe``, an
    old-scheme continuation's last extension is one non-digit and two digits, and a
    split part's is ``part`` and digits. That anchor is what
    keeps ``my.part1.zip.001`` in the numbered scheme on its full ``my.part1.zip``
    base rather than under ``.part``. ``test_volume_schemes_are_disjoint`` holds it.
    """
    for index, pattern in enumerate(_VOLUME_SCHEMES):
        match = pattern.match(name)
        if match is not None:
            return index, match.group("base")
    return None


# Volume 1 of an old-scheme set, in order of preference.
_OLD_RAR_FIRST_VOLUME_SUFFIXES = (".rar", ".exe", ".sfx")


# unrar's new-scheme step: ``N`` in ``name.partN.rar`` goes up by one and keeps its
# zero padding. It differs from ``_RAR_PART_RE``, which classifies a name rather than
# predicting unrar: no digit cap, an empty base, any character (a newline too) in the
# base. It accepts only ``.rar``, because ``next_rar_volume_name`` rewrites ``.exe``
# and ``.sfx`` to ``.rar`` first.
_UNRAR_PART_NAME_RE = re.compile(
    r"(?P<head>.*\.part)(?P<num>[0-9]+)(?P<ext>\.rar)",
    re.IGNORECASE | re.DOTALL | re.ASCII,
)


def rar_volume_name(stem: str, index: int, *, old_numbering: bool) -> str:
    """File name of volume ``index`` (1-based) of a set archivey writes or links.

    The closed form of :func:`next_rar_volume_name`'s walk from ``<stem>.rar`` or
    ``<stem>.part1.rar``. Old-style names run ``.rar``, ``.r00`` … ``.z99`` and on
    past ``z``; unrar reads a set of 1 500 volumes named that way. It does not follow
    ``partN`` names for an old-style set, so those are never used for one.
    """
    if not old_numbering:
        return f"{stem}.part{index}.rar"
    if index == 1:
        return f"{stem}.rar"
    number = index - 2
    return f"{stem}.{chr(ord('r') + number // 100)}{number % 100:02d}"


def next_rar_volume_name(name: str, *, old_numbering: bool) -> str | None:
    """The name unrar tries for the volume after ``name``, or ``None`` if unsure.

    A subset of unrar's ``NextVolumeName``: an ``.exe``, ``.sfx`` or missing
    extension counts as ``.rar``. The new scheme increments ``N`` in
    ``name.partN.rar``. The old scheme goes ``.rar`` -> ``.r00``, ``.r99`` ->
    ``.s00``, ``.z99`` -> ``.{00``, and the ``r`` of a ``.RAR`` keeps its case. Any
    other shape is ``None``. Shared by old-scheme discovery and the RAR backend,
    which predicts the names unrar will walk. The missing-extension case serves the
    backend's caller-supplied names; discovery never reaches it, because its volume
    1 always carries ``.rar``, ``.exe`` or ``.sfx``.
    """
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, "rar"
    elif ext.lower() in ("", "exe", "sfx"):
        ext = "rar"
    if not old_numbering:
        match = _UNRAR_PART_NAME_RE.fullmatch(f"{stem}.{ext}")
        if match is None:
            return None
        digits = match["num"]
        number = str(int(digits) + 1).zfill(len(digits))
        return f"{match['head']}{number}{match['ext']}"
    if ext.lower() == "rar":
        return f"{stem}.{ext[0]}00"
    match = _OLD_RAR_EXT_RE.fullmatch(ext)
    if match is None:
        return None
    letter, number = match["letter"], int(match["num"]) + 1
    if number == 100:
        code = ord(letter) + 1
        if code > sys.maxunicode:
            # No character follows U+10FFFF, so there is no next name to look for.
            return None
        letter, number = chr(code), 0
    return f"{stem}.{letter}{number:02d}"


# Each ordering key reads the part number back out of the pattern that classified the
# name, so a base that happens to contain another pattern's marker cannot capture it.
# A scan for the first ``.partN`` anywhere in the name would sort every part of
# ``my.part1.zip.001 … .003`` under the same key 1, and leave the concatenation order
# to ``iterdir``, which is arbitrary.
def _part_number(pattern: re.Pattern[str], name: str) -> int:
    """The part number ``pattern`` reads from ``name``; 0 when it does not match."""
    match = pattern.match(name)
    return int(match.group("part")) if match is not None else 0


def _part_digits(pattern: re.Pattern[str], name: str) -> tuple[int, int] | None:
    """Where the digits of the part number in ``name`` start and end, zeros included."""
    match = pattern.match(name)
    if match is None:
        return None
    marker = name[match.end("base") : match.end("part")]
    width = len(marker) - len(marker.rstrip("0123456789"))
    return match.end("part") - width, match.end("part")


def _part_width(pattern: re.Pattern[str], name: str) -> int:
    """How many digits, leading zeros included, carry the part number in ``name``."""
    digits = _part_digits(pattern, name)
    return 0 if digits is None else digits[1] - digits[0]


def _predicted_volume_name(scheme: int, named: str, part: int) -> str:
    """The name unrar or 7-Zip looks for as ``part``, starting from ``named``.

    Both tools keep the spelling and zero padding of the name they were given and
    replace only the number, which widens once it outgrows the padding (from
    ``q.part1.rar``, part 10 is ``q.part10.rar``). unrar also reads an ``.exe`` /
    ``.sfx`` first volume as ``.rar`` (:func:`next_rar_volume_name`).
    """
    digits = _part_digits(_VOLUME_SCHEMES[scheme], named)
    if digits is None:
        return named
    start, end = digits
    tail = named[end:]
    if scheme == _RAR_PART_SCHEME and tail.lower() != ".rar":
        tail = ".rar"
    return f"{named[:start]}{str(part).zfill(end - start)}{tail}"


def _pick_volume(
    candidates: list[Path], part: int, scheme: int, named: str, base: str
) -> Path:
    """One file for a part number that several names in the directory carry.

    ``q.part2.rar`` and ``q.part02.rar`` are both part 2, as are ``x.7z.002`` and
    ``x.7z.0002``, and on a case-sensitive filesystem so is ``Q.PART2.RAR``. unrar and
    7-Zip do not choose between them: each predicts the next name from the current one
    by adding one to the number and keeping the spelling and zero padding, starting
    from the name opened (unrar first goes back to volume 1 the same way). The padding
    widens when the number outgrows it, so from ``q.part1.rar`` part 10 is
    ``q.part10.rar``, not a stray ``q.part010.rar``. So the order of preference is:

    1. the name the caller opened, as spelled;
    2. a name padded like the predicted one (:func:`_predicted_volume_name`);
    3. the predicted name as spelled;
    4. a name spelling ``base`` as the opened name does, the rule old-scheme
       discovery applies to case variants (:func:`_old_rar_listed_file`);
    5. (RAR) a ``.rar`` over an SFX ``.exe`` / ``.sfx``, because unrar's predicted
       names carry ``.rar`` whichever way it walks, part 1 included;
    6. the lowest name.

    The last step makes the pick deterministic. Taking the first match in ``iterdir``
    order instead could read a stray of another width into the set.
    """
    pattern = _VOLUME_SCHEMES[scheme]
    predicted = _predicted_volume_name(scheme, named, part)
    predicted_width = _part_width(pattern, predicted)

    def rank(candidate: Path) -> tuple[bool, bool, bool, bool, bool, str]:
        name = candidate.name
        return (
            name != named,
            _part_width(pattern, name) != predicted_width,
            name != predicted,
            not name.startswith(base),
            scheme == _RAR_PART_SCHEME and not name.lower().endswith(".rar"),
            name,
        )

    return min(candidates, key=rank)


def _pick_volumes(parent: Path, scheme: int, base: str, name: str) -> list[Path] | None:
    """The sibling volumes of ``name``, one per part number, ordered by part."""
    pattern = _VOLUME_SCHEMES[scheme]
    grouped: dict[int, list[Path]] = {}
    for candidate in _siblings_with_base(parent, pattern, base):
        grouped.setdefault(_part_number(pattern, candidate.name), []).append(candidate)
    if len(grouped) <= 1:
        return None
    return [
        _pick_volume(grouped[part], part, scheme, name, base)
        for part in sorted(grouped)
    ]


def _is_old_scheme_first_volume_name(name: str) -> bool:
    """``<base>.rar`` / ``.exe`` / ``.sfx`` as old-scheme volume 1, not a partN/NNN name."""
    if (
        _NUMBERED_VOLUME_RE.match(name) is not None
        or _RAR_PART_RE.match(name) is not None
    ):
        return False
    return name.lower().endswith(_OLD_RAR_FIRST_VOLUME_SUFFIXES)


def _old_rar_listed_file(
    by_name: dict[str, list[Path]], wanted: str, base: str
) -> Path | None:
    """The file in the listing named ``wanted`` in any case, or ``None``.

    Of several that differ only in case, a name starting with ``base`` as spelled
    wins, then ``wanted`` as spelled, then the first by name.
    """
    candidates = sorted(
        (
            candidate
            for candidate in by_name.get(wanted.lower(), ())
            if candidate.is_file()
        ),
        key=lambda candidate: (
            not candidate.name.startswith(base),
            candidate.name != wanted,
            candidate.name,
        ),
    )
    return candidates[0] if candidates else None


# Discovery is best-effort when it is refused: a directory it may not list (one of mode
# ``0711``) or a file whose first bytes it may not read reads as "no sibling there". The
# file the caller named then opens alone, as with ``discover_volumes=False``, and a part
# it needs is reported missing by the check that refuses an incomplete set. Only an
# ``OSError`` counts (a refusal is ``PermissionError`` or ``FileNotFoundError``; a
# ``TimeoutError`` is an ``OSError`` too). Anything else (``MemoryError``, an archivey
# error) propagates, as DR-15a rules for an unknown exception. Discovery runs on local
# paths only: an ``fsspec`` source is never searched (``_resolve_single``).
def _log_discovery_miss(what: str, path: object, exc: BaseException) -> None:
    logger.debug(
        "Volume discovery could not %s %r, so it looks for no volumes there: %r",
        what,
        path,
        exc,
    )


def _listed(parent: Path) -> list[Path]:
    """The entries of ``parent``, or none when listing it is refused (an ``OSError``)."""
    try:
        return list(parent.iterdir())
    except OSError as exc:
        _log_discovery_miss("list", display_path(parent), exc)
        return []


# Both RAR signatures start with these bytes; every volume of a set carries one.
_RAR_MARKER_PREFIX = b"Rar!\x1a\x07"


def rar_volume_number(name: str) -> int | None:
    """The 1-based position of a RAR volume in its set, read from its name alone.

    ``name.partN.rar`` (or ``.sfx`` / ``.exe``) is ``N``. In the old scheme volume 1
    is ``<base>.rar`` / ``.exe`` / ``.sfx`` and ``.r00`` is volume 2, the closed form
    of unrar's walk (:func:`rar_volume_name`). ``None`` for a name neither scheme
    numbers: an old-scheme letter below ``r``, or past ``z`` in upper case, where
    unrar's walk steps through punctuation that has no lower-case pair.
    """
    match = _RAR_PART_RE.match(name)
    if match is not None:
        return int(match.group("part"))
    if _is_old_scheme_first_volume_name(name):
        return 1
    if _OLD_RAR_CONTINUATION_RE.match(name) is None:
        return None
    ext = name[name.rfind(".") + 1 :]
    letter = ext[0].lower() if "A" <= ext[0] <= "Z" else ext[0]
    offset = ord(letter) - ord("r")
    if offset < 0:
        return None
    number = offset * 100 + int(ext[1:]) + 2
    return number if number <= _MAX_VOLUME_PART else None


def _starts_like_rar(path: Path) -> bool:
    """Whether ``path`` starts with a RAR signature; ``False`` when reading it is
    refused (an ``OSError``)."""
    try:
        with path.open("rb") as handle:
            head = handle.read(len(_RAR_MARKER_PREFIX))
    except OSError as exc:
        _log_discovery_miss("read", display_path(path), exc)
        return False
    return head == _RAR_MARKER_PREFIX


def _collect_old_rar_volumes(parent: Path, base: str) -> list[Path] | None:
    """Volume 1, then each name unrar would look for next, then any past a gap.

    Volume 1 is ``<base>.rar``, else ``<base>.exe``, else ``<base>.sfx``. Every name,
    volume 1 included, is matched case-insensitively from one directory listing, as
    the other schemes group siblings, so ``ARCHIVE.RAR`` + ``ARCHIVE.R00`` is a set
    on a case-sensitive filesystem too. That holds once this function runs: opened
    from an SFX stub, ``discover_volume_siblings``' fast reject first needs
    ``<stem>.r00`` or ``<stem>.R00`` with the stub's own base spelling. Of two names
    that differ only in case, the one spelling ``base`` as given wins, then the one
    spelling the predicted name as given. The walk is bounded by
    ``_MAX_VOLUME_PART``, and by the listing: each step needs a file in it.

    Past the first missing name, and when volume 1 itself is missing, the other
    old-scheme names of the listing are placed by :func:`rar_volume_number`, so a
    set with a gap is still one set, and the reader lists everything in the volumes
    present. Those names are taken only when the file starts with a RAR signature,
    because the shape alone also matches an Info-ZIP ``backup.z01`` or a
    ``notes.t01``. The contiguous walk from volume 1 needs no such check: unrar
    itself would look for each of those names.
    """
    by_name: dict[str, list[Path]] = {}
    for candidate in _listed(parent):
        by_name.setdefault(candidate.name.lower(), []).append(candidate)
    first = None
    for suffix in _OLD_RAR_FIRST_VOLUME_SUFFIXES:
        first = _old_rar_listed_file(by_name, f"{base}{suffix}", base)
        if first is not None:
            break
    volumes: list[Path] = []
    if first is not None:
        volumes.append(first)
        current = first.name
        while len(volumes) < _MAX_VOLUME_PART:
            predicted = next_rar_volume_name(current, old_numbering=True)
            if predicted is None:
                break
            following = _old_rar_listed_file(by_name, predicted, base)
            if following is None:
                break
            volumes.append(following)
            current = following.name
    # Past a gap, or with no volume 1: the rest of the listing, by number.
    walked = len(volumes) + (0 if first is not None else 1)
    folded = base.lower()
    beyond: dict[int, Path] = {}
    for lower_name in by_name:
        match = _OLD_RAR_CONTINUATION_RE.match(lower_name)
        if match is None or match.group("base") != folded:
            continue
        number = rar_volume_number(lower_name)
        if number is None or number <= walked or number in beyond:
            continue
        candidate = _old_rar_listed_file(by_name, lower_name, base)
        if candidate is not None and _starts_like_rar(candidate):
            beyond[number] = candidate
    volumes.extend(beyond[number] for number in sorted(beyond))
    return volumes if len(volumes) > 1 else None


def _siblings_with_base(
    parent: Path, pattern: re.Pattern[str], base: str
) -> list[Path]:
    """The files in ``parent`` that ``pattern`` reads with ``base``, case-folded.

    The name tests run before ``is_file``, so a large local directory costs a
    ``stat`` per matching name, not one per entry.
    """
    folded = base.lower()
    return [
        candidate
        for candidate in _listed(parent)
        if (match := pattern.match(candidate.name)) is not None
        and match.group("base").lower() == folded
        and candidate.is_file()
    ]


def discover_volume_siblings(path: Path) -> list[Path] | None:
    """Return ordered sibling paths when ``path`` is part of a volume set, else ``None``.

    A sibling found this way that is a symlink is refused (:class:`OpenError`): in a
    directory others can write to, a planted ``x.part2.rar`` linking to a file the
    caller can read and they cannot would put that file's bytes into an extracted
    member. ``path`` itself may be a link, and so may its directory; the caller named
    those. A set listed explicitly is not discovered, so its links are kept.
    """
    volumes = _discover_volume_siblings(path)
    if volumes is not None:
        for volume in volumes:
            if volume.name != path.name and volume.is_symlink():
                raise _discovered_link_error(volume, path)
    return volumes


def _discovered_link_error(volume: Path, named: Path) -> OpenError:
    return OpenError(
        f"Volume {display_path(volume)}, found beside {display_path(named)}, is a "
        "symbolic link; archivey does not follow a link it found on its own. Pass "
        "the volumes as a list to read them anyway."
    )


def _discover_volume_siblings(path: Path) -> list[Path] | None:
    """:func:`discover_volume_siblings` without the symlink refusal.

    Classifies ``path``'s name first and touches the filesystem only for a name
    that can be a volume. An old-scheme continuation is part of the set only when
    :func:`_collect_old_rar_volumes` places it there.
    """
    name = path.name
    lower = name.lower()
    # A ``.zip`` pays one ``is_file`` here, for the ``.z01`` of a ``zip -s`` set.
    spanned = _spanned_zip_set(path)
    if spanned is not None:
        return spanned
    # A ``.arj``, ``.a01`` or ``.100`` pays one ``is_file`` and a read of 9 bytes.
    arj = _arj_set(path)
    if arj is not None:
        return arj
    # A ``.cab`` pays one ``is_file`` and a read of 36 bytes.
    cabinets = _cab_set(path)
    if cabinets is not None:
        return cabinets
    # Fast reject before any filesystem op: most opens (TAR/gz/plain .7z, and a ZIP past
    # the probe above) are not volume-shaped, so this saves a ``stat`` on every
    # open_archive. ``_volume_scheme_and_base`` also classifies SFX first members
    # (``*.exe.001``, ``*.part1.sfx``).
    classified = _volume_scheme_and_base(name)
    if classified is None:
        # Old-scheme volume 1: ``<base>.rar``, or an SFX ``<base>.exe`` /
        # ``<base>.sfx`` when no ``.rar`` is beside the continuations. This is
        # ``_is_old_scheme_first_volume_name`` without its two regex guards: the
        # classification just above already found that neither pattern matches,
        # and this path should stay cheap.
        if not lower.endswith(_OLD_RAR_FIRST_VOLUME_SUFFIXES):
            return None
        parent = path.parent
        # A stub ``*.exe`` / ``*.sfx`` is a volume candidate only when ``<stem>.r00`` or
        # ``<stem>.R00`` exists (up to two ``is_file``, no ``iterdir``) so 7-Zip
        # ``vol.exe`` + ``vol.exe.001`` still falls through to stub-follow. The probe
        # matches the extension's case but spells the base as the stub does, so
        # ``archive.exe`` beside ``ARCHIVE.R00`` is not an entry point (the set is
        # still found from ``ARCHIVE.R00``). Closing that would cost an ``iterdir``
        # on every ``.exe`` / ``.sfx`` open.
        if not lower.endswith(".rar") and not any(
            (parent / f"{path.stem}.{letter}00").is_file() for letter in ("r", "R")
        ):
            return None
        if not path.is_file():
            return None
        return _collect_old_rar_volumes(parent, name[: name.rfind(".")])
    if not path.is_file():
        return None
    scheme, base = classified
    parent = path.parent

    if scheme != _OLD_RAR_SCHEME:
        return _pick_volumes(parent, scheme, base, name)

    # A continuation belongs to the set when the walk from volume 1 reaches it, or
    # when it is a RAR volume past a gap or with volume 1 missing; ``siblings[0]`` is
    # then the first volume present. An unrelated ``notes.a01`` beside ``notes.rar``
    # is neither, and stays a lone file.
    volumes = _collect_old_rar_volumes(parent, base)
    if volumes is None:
        return None
    if any(volume.name.lower() == lower for volume in volumes):
        return volumes
    return None


def _spanned_zip_set(path: Path) -> list[Path] | None:
    """The parts of the ``zip -s`` spanned set ``path`` is a part of, in order, with
    the ``.zip`` last; ``None`` when it is not one.

    ``path`` is a part when it is a ``name.zip`` with ``name.z01`` beside it, or a
    ``name.zNN`` with ``name.zip`` beside it, and that ``.zip``'s end record names
    more than one disk. The record's disk count says which parts the set has, so a
    missing one is ``TruncatedError`` naming it, before anything else is read. A
    ``.zip`` whose record names one disk is an ordinary archive, read alone whatever
    stray ``.z01`` sits beside it.

    An ordinary ``.zip`` open pays one ``is_file`` here (two for an upper-case
    ``.ZIP``), for ``name.z01``; only a hit reads the ``.zip``'s end record. The other
    parts are probed by the names ``zip`` gives them, with the letter's case of the
    first one found, so a set renamed part by part is not found. A ``.zip`` found
    beside a named ``.zNN`` that is a symbolic link is refused before it is read, as
    any discovered part is (:func:`discover_volume_siblings`).
    """
    name = path.name
    parent = path.parent
    if name.lower().endswith(".zip"):
        base = name[:-4]
        letters = ("z", "Z") if name.endswith(".ZIP") else ("z",)
        letter = next(
            (each for each in letters if (parent / f"{base}.{each}01").is_file()), None
        )
        if not base or letter is None or not path.is_file():
            return None
        last, part = path, None
    else:
        match = _SPANNED_ZIP_PART_RE.match(name)
        if match is None:
            return None
        base, letter = match.group("base"), match.group("letter")
        part = int(match.group("part"))
        last = next(
            (
                candidate
                for candidate in (parent / f"{base}.zip", parent / f"{base}.ZIP")
                if candidate.is_file()
            ),
            None,
        )
        if part < 1 or last is None or not path.is_file():
            return None
        if last.is_symlink():
            raise _discovered_link_error(last, path)
    disks = _spanned_zip_disk_count(last)
    if disks <= 1 or disks > _MAX_VOLUME_PART + 1:
        return None
    if part is not None and part >= disks:
        # A stray ``.zNN`` past the parts the ``.zip`` names.
        return None
    parts: list[Path] = []
    missing: list[str] = []
    for number in range(1, disks):
        candidate = parent / f"{base}.{letter}{number:02d}"
        if candidate.is_file():
            parts.append(candidate)
            continue
        missing.append(candidate.name)
        if len(missing) == _MAX_ENUMERATED_PARTS:
            if number < disks - 1:
                missing.append("…")
            break
    if missing:
        raise TruncatedError(
            f"Incomplete spanned ZIP set for {display_path(last)}: its end record "
            f"names {disks} parts; missing {', '.join(missing)}"
        )
    parts.append(last)
    return parts


def _spanned_zip_disk_count(path: Path) -> int:
    """How many parts the end record of the ``.zip`` at ``path`` names; 1 when it
    names one, or when the file cannot be read (the open that follows says why)."""
    # Imported here: the parser is the ZIP backend's, and only a ``.zip`` with a
    # ``.z01`` beside it gets this far.
    from archivey.internal.backends.zip.parser import spanned_disk_count

    try:
        with path.open("rb") as handle:
            size = handle.seek(0, io.SEEK_END)

            def read_at(offset: int, n: int) -> bytes:
                handle.seek(offset)
                return handle.read(n)

            return spanned_disk_count(read_at, size)
    except OSError:
        return 1


def _arj_set(path: Path) -> list[Path] | None:
    """The volumes of the ARJ set ``path`` is one of, in order; ``None`` when it is not
    one.

    Each volume's main header says whether another follows. The set is the volumes
    beside ``path`` in the order of their numbers, up to the first that says none does,
    so a stray ``name.a07`` past the last volume is not in it. A number with no file is
    passed over, the ``.arj`` included, and the reader raises once it has listed the
    volumes there, as for a RAR set. A name counts only when the file starts as an ARJ
    archive does, since other files have names like these.

    An ``.arj`` of one volume pays one ``is_file`` and one read of 9 bytes. The
    directory is listed only for a file that is a volume, or could be the last.
    """
    match = _ARJ_VOLUME_RE.match(path.name)
    if match is None or not path.is_file():
        return None
    goes_on = _arj_volume_goes_on(path)
    if goes_on is None or (not goes_on and _arj_volume_number(match) == 0):
        return None
    base, ext = match.group("base", "ext")
    by_number: dict[int, Path] = {}
    # Of names that differ only in case: ``path`` itself, then one whose base, and then
    # whose suffix, has its case.
    for candidate in sorted(
        _siblings_with_base(path.parent, _ARJ_VOLUME_RE, base),
        key=lambda found: (
            found.name != path.name,
            not found.name.startswith(f"{base}."),
            found.suffix.isupper() != ext.isupper(),
            found.name,
        ),
    ):
        named = _ARJ_VOLUME_RE.match(candidate.name)
        assert named is not None, "_siblings_with_base matched it"
        by_number.setdefault(_arj_volume_number(named), candidate)
    volumes: list[Path] = []
    for number in sorted(by_number):
        volume = by_number[number]
        if volume.name != path.name and volume.is_symlink():
            # Before it is read.
            raise _discovered_link_error(volume, path)
        goes_on = _arj_volume_goes_on(volume)
        if goes_on is None:
            continue
        volumes.append(volume)
        if not goes_on:
            break
    if len(volumes) < 2 or not any(volume.name == path.name for volume in volumes):
        return None
    return volumes


def _arj_volume_number(match: re.Match[str]) -> int:
    """The number of the volume whose name ``_ARJ_VOLUME_RE`` matched, the ``.arj``
    being 0."""
    ext = match.group("ext").lower()
    return 0 if ext == "arj" else int(ext.removeprefix("a"))


def _arj_volume_goes_on(path: Path) -> bool | None:
    """Whether the main header of the ARJ file at ``path`` says another volume
    follows it (flag ``0x04``, the header's byte 8). ``None`` when it is not an ARJ
    file or cannot be read: an open of it says why."""
    try:
        with path.open("rb") as handle:
            head = handle.read(9)
    except OSError as exc:
        _log_discovery_miss("read", path, exc)
        return None
    if len(head) < 9 or head[:2] != b"\x60\xea":
        return None
    return bool(head[8] & 0x04)


def is_arj_set(volumes: Sequence[Path]) -> bool:
    """Whether discovered ``volumes`` are an ARJ set (:func:`_arj_set`). The first
    name alone does not say: numbered slices with the first 99 missing start at
    ``x.7z.100``."""
    return (
        len(volumes) > 1
        and _ARJ_VOLUME_RE.match(volumes[0].name) is not None
        and _arj_volume_goes_on(volumes[0]) is not None
    )


# CFHEADER up to its fixed end: the magic, the flags, the set's id and the cabinet's
# place in it. Then the sizes of the reserve areas, there with flag ``0x04``.
_CAB_HEADER = struct.Struct("<4s26xHHH")
_CAB_RESERVE = struct.Struct("<HBB")
_CAB_NAME_MAX = 256


class _CabVolume(NamedTuple):
    path: Path
    set_id: int
    index: int
    """The cabinet's place in its set, from 0."""
    previous: bytes
    """The file name its header gives for an earlier cabinet, ``b""`` for none."""
    next: bytes


def _cab_set(path: Path) -> list[Path] | None:
    """The cabinets of the set ``path`` is one of, in order; ``None`` when it is not a
    ``.cab`` of a set, or no other cabinet of the set is there.

    The names say nothing here: each cabinet's header holds the file names of an earlier
    cabinet and of the next one, and its own place in the set. Those names come from the
    archive, so only their last component is used, and only to pick a file from
    ``path``'s folder, which counts when it is a cabinet of the same set in a place not
    taken yet. The earlier cabinet named is the one where the file continued into this
    one starts, which can be several back, so the ones between are found by going on
    from there. A cabinet that is not there leaves a gap, and the reader raises once it
    has listed the others.

    The names' case may differ: ``makecab`` sets come from file systems that ignore it.
    """
    if not path.name.lower().endswith(".cab") or not path.is_file():
        return None
    opened = _cab_volume(path)
    if opened is None or not (opened.previous or opened.next):
        return None
    files: dict[str, list[Path]] = {}
    for candidate in _listed(path.parent):
        files.setdefault(candidate.name.lower(), []).append(candidate)
    found = {opened.index: opened}
    todo = [opened]
    while todo:
        cabinet = todo.pop()
        at = cabinet.index
        # Each name, the place right beside this one, and the places it may stand for.
        for name, beside_it, places in (
            (cabinet.previous, at - 1, range(at)),
            (cabinet.next, at + 1, range(at + 1, at + 2)),
        ):
            if not name or beside_it in found:
                continue
            other = _named_cabinet(name, files, path)
            if (
                other is not None
                and other.set_id == opened.set_id
                and other.index in places
                and other.index not in found
            ):
                found[other.index] = other
                todo.append(other)
    if len(found) < 2:
        return None
    return [found[index].path for index in sorted(found)]


def _named_cabinet(
    raw: bytes, files: dict[str, list[Path]], opened: Path
) -> _CabVolume | None:
    """The cabinet a header names ``raw``, from ``files``: the files in the folder of
    ``opened`` by their lower-case names."""
    for encoding in ("utf-8", "cp1252"):
        name = re.split(r"[\\/]", raw.decode(encoding, "replace"))[-1]
        same = sorted(
            files.get(name.lower(), ()), key=lambda file: (file.name != name, file)
        )
        if same:
            break
    else:
        return None
    if same[0].name != opened.name and same[0].is_symlink():
        # Before it is read.
        raise _discovered_link_error(same[0], opened)
    return _cab_volume(same[0]) if same[0].is_file() else None


def _cab_volume(path: Path) -> _CabVolume | None:
    """What the header of the cabinet at ``path`` says of its set. ``None`` when it is
    not a cabinet or cannot be read: an open of it says why."""
    names = [b"", b""]
    try:
        with path.open("rb") as handle:
            head = handle.read(_CAB_HEADER.size)
            if len(head) < _CAB_HEADER.size:
                return None
            magic, flags, set_id, index = _CAB_HEADER.unpack(head)
            if magic != b"MSCF":
                return None
            if flags & 3:
                if flags & 4:
                    reserve = handle.read(_CAB_RESERVE.size)
                    if len(reserve) < _CAB_RESERVE.size:
                        return None
                    handle.seek(_CAB_RESERVE.unpack(reserve)[0], io.SEEK_CUR)
                # Each neighbour's file name, then its disk's label.
                rest = handle.read(4 * _CAB_NAME_MAX).split(b"\0")
                for side in (0, 1):
                    if flags & (1 << side) and len(rest) > 2:
                        names[side] = rest[0][:_CAB_NAME_MAX]
                        rest = rest[2:]
    except OSError as exc:
        _log_discovery_miss("read", path, exc)
        return None
    return _CabVolume(path, set_id, index, names[0], names[1])


def is_cab_set(volumes: Sequence[Path]) -> bool:
    """Whether discovered ``volumes`` are a cabinet set (:func:`_cab_set`), and not the
    byte slices of one cabinet, whose header names no neighbour."""
    if len(volumes) < 2:
        return False
    first = _cab_volume(volumes[0])
    return first is not None and bool(first.previous or first.next)


def is_spanned_zip_set(volumes: Sequence[Path]) -> bool:
    """Whether discovered ``volumes`` are a ``zip -s`` set (:func:`_spanned_zip_set`),
    which ends in its ``.zip``; no RAR or numbered set does."""
    return len(volumes) > 1 and volumes[-1].name.lower().endswith(".zip")


def is_sfx_stub_name(name: str) -> bool:
    """True for ``*.exe`` / ``*.sfx`` names that are not already volume-shaped."""
    return _is_old_scheme_first_volume_name(name) and not name.lower().endswith(".rar")


def first_volume_for_stub(path: Path) -> Path | None:
    """Return the split first volume beside a stub-only ``.exe`` / ``.sfx``, if any.

    7-Zip's ``-sfx -v`` always writes a standalone stub with no archive magic, then
    names the volumes three different ways:

    - Linux: ``vol.exe.001`` (the stub's own name plus ``.001``)
    - Windows 7z: ``vol.7z.001``
    - Windows ZIP: ``vol.zip.001``

    Opening the stub should work for every one of those, otherwise ``open_archive``
    on ``vol.exe`` succeeds on Linux and fails on Windows for the same producer
    flag. The stub is still not a volume sibling — this only names the file to
    hand to :func:`discover_volume_siblings`.

    A path that is already volume-shaped (``vol.exe.001``, ``rv.part1.exe``) is not
    a stub. Two matching first volumes beside the stub is a refusal, not a guess, and
    a first volume that is a symbolic link is refused with :class:`OpenError`: it was
    found, not named.
    """
    name = path.name
    if not is_sfx_stub_name(name):
        return None
    if not path.is_file():
        return None
    # Exact names, not ``iterdir``. A random ``.exe`` with no volumes beside it
    # is the common miss; walking a large directory there is wasted work.
    # Windows ``is_file`` is case-insensitive; Linux is not, so ``VOL.ZIP.001``
    # beside ``vol.exe`` is only found there if the caller used that casing.
    stem = name[: name.rfind(".")]
    candidates = (
        path.parent / f"{name}.001",
        path.parent / f"{stem}.7z.001",
        path.parent / f"{stem}.zip.001",
    )
    found = [candidate for candidate in candidates if candidate.is_file()]
    if len(found) == 1:
        # Found, not named: refused as a link, as a discovered sibling is
        # (:func:`discover_volume_siblings`), which only tests the parts after it.
        if found[0].is_symlink():
            raise _discovered_link_error(found[0], path)
        return found[0]
    if len(found) > 1:
        names = ", ".join(sorted(candidate.name for candidate in found))
        raise UnsupportedFeatureError(
            f"{display_path(path)} has no archive magic, and more than one split "
            f"first volume sits beside it ({names}). Open one of those files.",
            archive_name=path.as_posix(),
        )
    return None


# Size of the LRU of open Path volume handles. Two or three absorb SharedView pairs that
# straddle a part boundary (concurrent_operations=True). Not a refusal: a 100-part
# set still reads. Past this many distinct Path volumes in the working set, each
# cache miss is an open()+close() on that read. Growing the cache to the volume
# count would hold one descriptor per part again.
_PATH_HANDLE_CACHE_SIZE = 3


def _fd_limit_text() -> str:
    try:
        import resource

        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (ImportError, AttributeError, OSError, ValueError):
        return "the process file-descriptor limit"
    return f"the process file-descriptor limit is {soft}"


def _raise_volume_open_error(path: Path, exc: OSError) -> NoReturn:
    """Raise for a failed ``stat`` or ``open`` of the volume at ``path``: the
    ``OSError`` itself, as a missing or unreadable first path does, except when the
    process is out of file descriptors. That is the system running short, not the
    file, so it is :class:`ResourceUnavailableError`, with ``exc`` as its cause."""
    if exc.errno in (errno.EMFILE, errno.ENFILE):
        raise archiveys_own(
            ResourceUnavailableError(
                f"Too many open files to open volume; {_fd_limit_text()}",
                archive_name=path.as_posix(),
            )
        ) from exc
    raise exc


@dataclass
class _CachedPathHandle:
    """An open handle on one Path volume, kept in :class:`ConcatenatedFile`'s LRU.

    ``synced`` is true while the handle's position is known to match the
    concatenation's cursor in that volume, so a sequential read needs no ``seek``.
    A seek into the volume, or a read that advances into it, clears it, so the next
    read seeks the handle first.
    """

    stream: BinaryIO
    synced: bool = False


class ConcatenatedFile(io.RawIOBase, BinaryIO):
    """Seekable read-only concatenation of volume streams.

    Path volumes are sized with ``stat`` and opened lazily into a small LRU of
    handles (``_PATH_HANDLE_CACHE_SIZE``). Sequential drains and a pair of
    alternating views stay inside that cache; a working set larger than the
    constant evicts on every miss, and those reads pay ``open``+``close``.
    Bytes are sampled at ``open()`` / ``read()``, not pinned by a
    construction-time descriptor: replacing a part after construction is
    visible on the next open of that part.
    Caller-supplied streams stay open, are never closed here, and are re-seeked
    before every read (the caller may have moved them). A stream volume is its
    whole extent, not the part after wherever its cursor happens to sit: sizing
    seeks to the end and every read seeks to an offset measured from 0, so the
    position the caller hands it in is ignored. Pass a sliced view to contribute
    a window of a larger stream.

    ``stitched_tar`` joins a GNU tar multi-volume set: every later volume opens with
    headers that are not part of the archive, and its ``skips`` drops that many bytes
    from the start of each volume (:func:`_stitched_tar_volumes`). Offsets and
    :attr:`volume_ranges` count only the bytes kept.
    """

    def __init__(
        self,
        sources: Sequence[Path | BinaryIO],
        *,
        stitched_tar: StitchedTar | None = None,
    ) -> None:
        super().__init__()
        # First, before anything that can raise: ``close()`` reads it, and
        # ``IOBase.__del__`` calls ``close()`` on an instance whose ``__init__``
        # refused its input.
        self._path_handles: OrderedDict[int, _CachedPathHandle] = OrderedDict()
        if not sources:
            raise _UsageValueError("at least one volume is required")
        # A path volume is opened again for reads, so it is kept absolute. The error for
        # one that cannot be sized, below, names it as given.
        given = sources
        sources = [
            absolute_path(source) if isinstance(source, Path) else source
            for source in sources
        ]
        # Retained so format-specific openers (RAR) can recover real volume paths —
        # unrar needs sibling files on disk, not a concatenated byte stream.
        self._volume_paths: list[Path] = [
            source for source in sources if isinstance(source, Path)
        ]
        self._volume_items: list[Path | BinaryIO] = list(sources)
        self._stitched_tar = stitched_tar
        self._skips: list[int] = (
            list(stitched_tar.skips) if stitched_tar else [0] * len(sources)
        )
        assert len(self._skips) == len(sources)
        # Every read seeks the volume it lands in, so one member stream among the
        # parts makes a read near its end a re-decode of that member.
        self._seek_is_expensive = any(
            not isinstance(source, Path) and seek_is_expensive(source)
            for source in sources
        )
        offsets = [0]
        total = 0
        for source in given:
            if isinstance(source, Path):
                # No handle: a 100-part set must not hold 100 descriptors from
                # construction, and sizing does not need one.
                try:
                    st = os.stat(source)
                except OSError as exc:
                    # A volume path that is missing or unreadable, listed by the
                    # caller or discovered, raises its OSError, as the first does.
                    # A numbering gap among paths that exist is TruncatedError in
                    # _validate_byte_slice_completeness — discovery expected a
                    # part that is not in the set.
                    _raise_volume_open_error(source, exc)
                if not stat.S_ISREG(st.st_mode):
                    raise OpenError(
                        "volume is not a regular file",
                        archive_name=source.as_posix(),
                    )
                size = st.st_size
            else:
                if not is_seekable(source):
                    # The check a lone stream gets: it trusts ``seekable()`` and
                    # catches a pipe that claims to seek.
                    raise StreamNotSeekableError("all volume streams must be seekable")
                try:
                    pos = source.tell()
                    size = source.seek(0, os.SEEK_END)
                    source.seek(pos)
                except (OSError, AttributeError, io.UnsupportedOperation) as exc:
                    # Same refusal as a non-seekable *single* source, so it gets
                    # the same type: a volume set is concatenated by offset and
                    # cannot be joined from a forward-only stream. Paths are
                    # always seekable; this check is for caller-supplied streams
                    # only. (Keep "type:" out of a comment's first position;
                    # tests/test_no_stray_type_comments.py.)
                    raise StreamNotSeekableError(
                        "all volume streams must be seekable"
                    ) from exc
            total += size - self._skips[len(offsets) - 1]
            offsets.append(total)
        self._offsets = offsets
        self._size = total
        self._pos = 0
        self.volume_count = len(sources)
        self._vol_index = 0
        self._vol_offset = 0
        self._recompute_cursor()

    @property
    def volume_paths(self) -> list[Path]:
        """Path volumes in order, when every volume was a ``Path``; else empty."""
        if len(self._volume_paths) != self.volume_count:
            return []
        return list(self._volume_paths)

    @property
    def stitched_tar(self) -> StitchedTar | None:
        """The GNU tar multi-volume set this joins, the headers between its volumes
        dropped; ``None`` for any other set."""
        return self._stitched_tar

    @property
    def volume_items(self) -> list[Path | BinaryIO]:
        """Original volume sources in order (paths and/or streams)."""
        return list(self._volume_items)

    @property
    def seek_is_expensive(self) -> bool:
        """Whether a stream volume may re-decode on a seek (see ``seek_is_expensive``)."""
        return self._seek_is_expensive

    def nearest_resume_offset(self, target: int) -> int | None:
        """The offset, at or before ``target``, that a seek to ``target`` reads from.

        ``target`` when no volume's seek is expensive. Otherwise the volume that holds
        ``target`` is asked, in its own offsets: a path answers ``target``, a remote
        volume (a ``RangeSource``) too, and a member stream its decoder's restart
        point. ``None`` when that volume cannot answer, or answers 0 for a later
        target: a member view clamps a point behind its own start to 0, and
        ``seeks_to_end_are_cheap`` refuses that 0 only at the start of the set.
        """
        if not self._seek_is_expensive:
            return target
        if target < 0 or self._size == 0:
            return None
        index = min(bisect_right(self._offsets, target) - 1, self.volume_count - 1)
        start = self._offsets[index]
        source = self._volume_items[index]
        if isinstance(source, Path):
            return target
        skip = self._skips[index]
        inner = ask_resume_offset(source, skip + target - start)
        if inner is None or inner < skip or (inner == skip and target > start):
            return None
        return start + inner - skip

    @property
    def volume_ranges(self) -> list[tuple[int, int]]:
        """``(start, size)`` of each volume in the concatenated byte space.

        Lets a format opener read one volume at a time through whatever it
        already holds over the concatenation — a ``SharedSource`` view, say —
        instead of reopening the originals. RAR's header walk needs each volume
        as an independent stream positioned at its start, which the whole
        concatenation cannot provide.
        """
        return [
            (self._offsets[index], self._offsets[index + 1] - self._offsets[index])
            for index in range(self.volume_count)
        ]

    @property
    def size(self) -> int:
        return self._size

    @override
    def readable(self) -> bool:
        return True

    @override
    def writable(self) -> bool:
        return False

    @override
    def seekable(self) -> bool:
        return True

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self._pos

    def _close_all_path_handles(self) -> None:
        handles = list(self._path_handles.values())
        self._path_handles.clear()
        for handle in handles:
            handle.stream.close()

    def _open_path_volume(self, path: Path) -> BinaryIO:
        try:
            return open(path, "rb")
        except OSError as exc:
            _raise_volume_open_error(path, exc)

    def _recompute_cursor(self) -> None:
        """Set volume index/offset from ``_pos``. Sequential ``read`` advances instead."""
        if self._pos >= self._size:
            self._vol_index = self.volume_count
            self._vol_offset = 0
            return
        index = bisect_right(self._offsets, self._pos) - 1
        self._vol_index = index
        self._vol_offset = self._pos - self._offsets[index]
        cached = self._path_handles.get(index)
        if cached is not None:
            cached.synced = False

    def _advance_volume(self) -> None:
        self._vol_index += 1
        self._vol_offset = 0
        n = self.volume_count
        while (
            self._vol_index < n
            and self._offsets[self._vol_index + 1] == self._offsets[self._vol_index]
        ):
            self._vol_index += 1
        cached = self._path_handles.get(self._vol_index)
        if cached is not None:
            # Sequential advance into a cached volume: the handle still sits
            # wherever the last user left it. Clear synced so the next read
            # seeks it; do not assume it is at 0 just because we did not seek.
            cached.synced = False

    def _ensure_current_stream(self) -> BinaryIO:
        source = self._volume_items[self._vol_index]
        if not isinstance(source, Path):
            # Caller-owned: never close it. ``_path_handles`` is Path-only, so a
            # mixed set can keep a Path handle cached while this stream is current.
            return source
        cached = self._path_handles.get(self._vol_index)
        if cached is not None:
            self._path_handles.move_to_end(self._vol_index)
            return cached.stream
        while len(self._path_handles) >= _PATH_HANDLE_CACHE_SIZE:
            _old_index, old = self._path_handles.popitem(last=False)
            old.stream.close()
        stream = self._open_path_volume(source)
        self._path_handles[self._vol_index] = _CachedPathHandle(stream)
        return stream

    def _seek_current_stream(self, stream: BinaryIO) -> None:
        source = self._volume_items[self._vol_index]
        if isinstance(source, Path):
            cached = self._path_handles[self._vol_index]
            if cached.synced:
                return
            stream.seek(self._skips[self._vol_index] + self._vol_offset)
            cached.synced = True
            return
        # Borrowed: the caller may have moved it, so seek every time. ``synced`` is
        # Path-only because that invariant is not enforceable on a stream we do
        # not own.
        stream.seek(self._skips[self._vol_index] + self._vol_offset)

    @override
    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        self._checkClosed()
        self._pos = resolve_seek(offset, whence, pos=self._pos, end=lambda: self._size)
        self._recompute_cursor()
        return self._pos

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        # RawIOBase's own readinto raises NotImplementedError; this class overrides
        # read() instead, so buffering it (io.BufferedReader) needs this bridge.
        return readinto_via_read(self, b)

    @override
    def read(self, n: int = -1) -> bytes:
        self._checkClosed()
        if self._pos >= self._size:
            return b""
        if n is None or n < 0:
            n = self._size - self._pos
        else:
            n = min(n, self._size - self._pos)
        # A raise discards ``out``. Put ``_pos`` back so a retry re-delivers
        # the prefix instead of skipping it.
        start_pos = self._pos
        out = bytearray()
        try:
            while n > 0 and self._pos < self._size:
                vol_end = self._offsets[self._vol_index + 1]
                available = vol_end - self._pos
                to_read = min(n, available)
                stream = self._ensure_current_stream()
                self._seek_current_stream(stream)
                # ``None`` is a non-blocking caller stream with nothing ready, not
                # a volume that ended early: it raises ``BlockingIOError``.
                chunk = read_blocking(stream, to_read)
                if not chunk:
                    source = self._volume_items[self._vol_index]
                    archive_name = (
                        source.as_posix() if isinstance(source, Path) else None
                    )
                    raise archiveys_own(
                        TruncatedError(
                            "volume ended before its recorded size",
                            archive_name=archive_name,
                        )
                    )
                got = len(chunk)
                out.extend(chunk)
                self._pos += got
                self._vol_offset += got
                n -= got
                if self._pos >= vol_end:
                    self._advance_volume()
        except BaseException:  # restore cursor; the original error re-raises
            self._pos = start_pos
            self._recompute_cursor()
            raise
        return bytes(out)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._close_all_path_handles()
        finally:
            super().close()


# How many part numbers an error message spells out before it gives a count instead.
_MAX_ENUMERATED_PARTS = 8


class JoinedViews(ConcatenatedFile):
    """Views over one source read back to back as one stream; closes the views.

    For a member whose bytes sit in several places in the archive: a RAR member split
    across volumes, an ISO file in more than one extent.
    """

    def __init__(self, views: list[BinaryIO]) -> None:
        self._views = views
        super().__init__(views)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            super().close()
        finally:
            for view in self._views:
                view.close()


class ZeroRun(io.RawIOBase):
    """``length`` zero bytes, seekable: an unrecorded extent of a file."""

    def __init__(self, length: int) -> None:
        super().__init__()
        self._length = length
        self._position = 0

    @override
    def readable(self) -> bool:
        return True

    @override
    def seekable(self) -> bool:
        return True

    @override
    def tell(self) -> int:
        return self._position

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        self._position = resolve_seek(
            offset, whence, pos=self._position, end=lambda: self._length
        )
        return self._position

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        with memoryview(b) as outer, outer.cast("B") as view:
            n = max(0, min(len(view), self._length - self._position))
            view[:n] = bytes(n)
        self._position += n
        return n


def _enumerate_parts(parts: Sequence[int], total: int | None = None) -> str:
    """Render part numbers for an error message, capped so a big set stays readable.

    ``total`` is how many there really are, when ``parts`` is only the prefix worth
    printing. Counting the prefix instead would understate the answer, which is the
    one thing this message exists to give.
    """
    total = len(parts) if total is None else total
    if len(parts) <= _MAX_ENUMERATED_PARTS and total == len(parts):
        return ", ".join(str(part) for part in parts)
    shown = ", ".join(str(part) for part in parts[:_MAX_ENUMERATED_PARTS])
    return f"{shown}, … ({total} in total)"


def _byte_slice_sequence_error(
    base: str, numbered: Sequence[int], *, first: int = 1
) -> str:
    """Say what is wrong with a numbered set: a repeat, a part below ``first`` (1, or 0
    for a split set numbered from 0: :func:`_first_part_number`), a gap, or order.

    The branches run in that order because each one establishes the premise the next
    needs: after the repeat branch the parts are distinct, and after the below-``first``
    branch they all lie in ``first..max``, which is what makes
    ``max - first + 1 - len`` the exact number missing.

    Everything this builds is bounded by ``len(numbered)`` — the number of files on
    disk — never by the part numbers themselves. A part number comes from a filename
    (``_NUMBERED_VOLUME_RE`` accepts parts up to 999 999), so sizing anything by
    ``max(numbered)`` would let a sibling named ``foo.7z.999999`` decide an
    allocation. The set is required to be exactly ``first..`` its last part, so only a
    part at or below that can be described as missing; anything above it is out of range
    by construction.
    """
    counts = Counter(numbered)
    repeated = sorted(part for part, count in counts.items() if count > 1)
    if repeated:
        noun = "part" if len(repeated) == 1 else "parts"
        return (
            f"Repeated volume in multi-volume set for {base}: "
            f"{noun} {_enumerate_parts(repeated)} given more than once"
        )
    # A part below ``first`` has to be named before any counting, because the
    # arithmetic below assumes every part is in first..max and a 0 makes the count
    # come out at or under zero — which would report a set with a real gap as
    # merely out of order, while it is in ascending order and so cannot be
    # reordered into shape.
    # ``split -b … -d`` numbers from 000 and leaves a base name the numbered pattern
    # matches, so this is a real shape, not a hostile one. Bounded by the file count.
    # It is reached only when ``first`` is 1, so the message's "from 1" holds.
    below_one = sorted(part for part in counts if part < first)
    if below_one:
        noun = "part" if len(below_one) == 1 else "parts"
        return (
            f"Multi-volume set for {base} is not numbered from 1: "
            f"{noun} {_enumerate_parts(below_one)} — parts must run 1, 2, … N"
        )
    # No repeats and nothing below ``first``, so the parts on disk are distinct and
    # all lie in first..max. The count of missing ones is then arithmetic and needs
    # no list: the set has to run first..max, and len(numbered) of them are here.
    # Only the prefix that will actually be printed is enumerated, bounded by the
    # file count plus the cap — never by the part numbers, which come from filenames.
    total_missing = max(numbered) - first + 1 - len(numbered)
    if total_missing > 0:
        scan_to = min(max(numbered), first + len(numbered) + _MAX_ENUMERATED_PARTS)
        missing = [part for part in range(first, scan_to + 1) if part not in counts]
        noun = "part" if total_missing == 1 else "parts"
        return (
            f"Incomplete multi-volume set for {base}: "
            f"missing {noun} {_enumerate_parts(missing, total_missing)}"
        )
    return (
        f"Out-of-order multi-volume set for {base}: parts "
        f"{_enumerate_parts(numbered)} — concatenation needs them in ascending order"
    )


def _old_rar_bases(paths: Sequence[PurePath]) -> frozenset[str]:
    """The case-folded bases of every old-scheme continuation in the sequence."""
    return frozenset(
        match.group("base").lower()
        for match in (_OLD_RAR_CONTINUATION_RE.match(path.name) for path in paths)
        if match is not None
    )


def _is_old_rar_first_volume_name_in(name: str, old_rar_bases: frozenset[str]) -> bool:
    """Is this ``.partN.rar`` really volume 1 of an old-scheme set based on its stem?

    ``Show.part1.rar`` reads two ways, and neither the name nor the order the patterns
    are tried in can settle it: part 1 of the ``.partN`` set based on ``Show``, or
    volume 1 of the old-scheme set based on ``Show.part1``. Only the rest of the
    sequence knows — if ``Show.part1.r00`` is in it, the second reading is the one
    that makes the sequence a single archive, and it is the one
    :func:`discover_volume_siblings` produces from any of its continuation names. Not
    from ``Show.part1.rar`` itself: ``_RAR_PART_RE`` claims that name first there
    too, the grouping finds a single part number and discovery returns ``None``, so
    volume 1 of such a set is not an entry point. That gap is discovery's, not this
    function's, and closing it would change behaviour.

    For a single name, the patterns' trailing anchors keep ``my.part1.zip.001`` in
    the numbered scheme. This is a similar hazard one level up, where a name has to be
    read against the sequence around it rather than on its own.
    """
    if _RAR_PART_RE.match(name) is None:
        return False
    return name[: name.rfind(".")].lower() in old_rar_bases


def _sequence_scheme_and_base(
    name: str, old_rar_bases: frozenset[str]
) -> tuple[int, str] | None:
    """:func:`_volume_scheme_and_base`, with the sequence's old-scheme bases."""
    if _is_old_rar_first_volume_name_in(name, old_rar_bases):
        return None
    return _volume_scheme_and_base(name)


def _different_sets_error(first: str, second: str) -> _UsageValueError:
    # DR-15's value half: the volume sequence is a usable type whose value (parts of
    # two sets) the call refuses. That holds when sibling discovery built the sequence
    # from one path too: the path named a part of a set archivey cannot join.
    return _UsageValueError(
        f"Volume parts belong to different sets: {display_path(first)} and "
        f"{display_path(second)}. A volume sequence must be the parts of one archive; "
        f"concatenating parts of two would produce bytes that are neither."
    )


def _validate_volume_sequence_bases(paths: Sequence[PurePath]) -> None:
    """Require the sequence to name the parts of one archive, as far as names can say.

    Parts of two different sets concatenate into bytes that are neither archive, and
    the numbering cannot tell you so: ``alpha.zip.001`` and ``beta.zip.002`` are a
    perfectly good ``1, 2``. Discovery already filters siblings by base, so this is
    the explicit path's equivalent — ``open_archive([…])`` with a caller's own
    ``sorted(glob("*.zip.*"))`` or ``sorted(glob("*.rar"))`` over a directory holding
    more than one set.

    Three things are checked, and the second and third exist because one alone leaves
    the caller above unprotected:

    1. Every name carrying a part marker must be in the same scheme. A base means
       something different in each — ``alpha.part1.rar``'s is the stem before
       ``.part``, ``alpha.zip.001``'s includes the archive extension — so comparing
       across them is meaningless, and a sequence populating two of them is two sets.
       One name reads two ways and is settled by the sequence rather than by itself:
       ``Show.part1.rar`` beside ``Show.part1.r00`` is that set's volume 1, not a
       ``.partN`` part — see :func:`_is_old_rar_first_volume_name_in`.
    2. Within that scheme the bases must agree, compared case-folded the way
       ``discover_volume_siblings`` groups siblings, so this never refuses a set
       discovery would have accepted.
    3. A name with no part marker that is nonetheless volume-shaped — ``<base>.rar``,
       or ``<base>.exe`` / ``.sfx`` for an SFX — is volume 1 of an old-scheme set and
       only belongs beside old-scheme parts (``.r00`` … ``.s00`` …) sharing its stem.
       Beside a ``.partN`` set it has no role at all, since that scheme spells its own
       volume 1 ``alpha.part1.rar``. Beside a numbered set only the executable
       spellings make sense, as the stub 7-Zip writes next to ``vol.exe.001``; a
       ``.rar`` there is a second archive. Without this the sequences the first two
       checks do catch are trivially reachable in the shapes they do not:
       ``[alpha.part1.rar, alpha.part2.rar, beta.rar]`` is one ``sorted(glob("*.rar"))``
       away.

    A name that is neither is passed over rather than ending the check — the globs
    above also return ``alpha.zip.bak`` and ``notes.zip.old``, and stopping at one
    would leave the parts around it unchecked depending only on where the stray
    sorted. A stray whose extension is one non-digit and two digits (``readme.p12``,
    ``notes.e01``) is not passed over: it has the old-scheme part shape, so beside
    parts of another scheme or another base, rule 1 or 2 refuses the sequence. That
    false refusal is the recorded cost of classifying old-scheme parts with
    discovery's own pattern (see the comment at ``_OLD_RAR_CONTINUATION_RE``).

    What this guarantees is still narrower than "the parts of one archive", and three
    residues stay.

    A sequence in which *no* name carries a part number is not checked at all, because
    nothing in it says any of those names is a volume: ``[alpha.rar, beta.rar]`` is two
    complete archives and joins. Rule 3 reads a bare ``<base>.rar`` against the marked
    parts around it, and with none there is nothing to read it against — refusing it
    instead would refuse a single-volume RAR passed as a one-element list, which is a
    documented way to call this.

    Parts with the same base in *different directories* join, which discovery could
    never produce but ``docs/opening.md`` advertises this path for.

    And on a case-sensitive filesystem ``gamma.zip.001`` and ``GAMMA.zip.002`` are
    genuinely distinct files that the case-folding lets through.
    """
    marked_scheme: int | None = None
    marked_base = ""
    unmarked: list[str] = []
    old_rar_bases = _old_rar_bases(paths)
    for path in paths:
        classified = _sequence_scheme_and_base(path.name, old_rar_bases)
        if classified is None:
            if _is_old_scheme_first_volume_name(
                path.name
            ) or _is_old_rar_first_volume_name_in(path.name, old_rar_bases):
                unmarked.append(path.name)
            continue
        scheme, part_base = classified
        if marked_scheme is None:
            marked_scheme, marked_base = scheme, part_base
        elif scheme != marked_scheme:
            raise _UsageValueError(
                f"Volume parts belong to different sets: {display_path(marked_base)} "
                f"is named {_SCHEME_NAMES[marked_scheme]} and "
                f"{display_path(part_base)} is named {_SCHEME_NAMES[scheme]}. A volume "
                f"sequence must be the parts of one archive, which are all named the "
                f"same way; concatenating parts of two would produce bytes that are "
                f"neither."
            )
        elif part_base.lower() != marked_base.lower():
            raise _different_sets_error(marked_base, part_base)

    if marked_scheme is None:
        # Nothing in the sequence carries a part number, so nothing in it says any of
        # these names is a volume at all and there is no set to be inconsistent with.
        # This is the third residue: `[alpha.rar, beta.rar]` is two complete archives
        # and still joins. Refusing it would mean refusing a single-volume RAR passed
        # as a one-element list, which is a documented way to call this.
        return

    for name in unmarked:
        stem = name[: name.rfind(".")]
        if marked_scheme == _OLD_RAR_SCHEME:
            # Volume 1 of the old scheme. `_collect_old_rar_volumes` looks this name
            # up as the continuations' base plus a suffix, so the stem is that base.
            if stem.lower() != marked_base.lower():
                raise _different_sets_error(marked_base, stem)
        elif marked_scheme == _NUMBERED_SCHEME and name.lower().endswith(
            (".exe", ".sfx")
        ):
            # The 7-Zip stub beside `vol.exe.001`. Its own name is not derived from the
            # parts' base (`vol.exe`), so there is nothing to compare — only the
            # executable spelling says whether it can be a stub at all, and a `.rar`
            # in this position is a second archive.
            continue
        else:
            raise _different_sets_error(marked_base, stem)


def _validate_byte_slice_completeness(paths: Sequence[PurePath]) -> None:
    """Require ``name.EXT.001 … .00N`` (or ``name.EXT.part1 … N``) parts to be
    numbered 1..N with no gaps (``0..N-1`` for a split set with a part 0,
    :func:`_first_part_number`).

    Concatenating a set with a hole produces bytes that are neither the original
    archive nor recognisably broken at the join, so the missing part is caught here
    by name rather than left to surface as corruption somewhere in the middle. Only
    the byte-slice schemes have a number to check: RAR volumes are self-describing and
    the RAR backend reads their order from headers. Whether the parts belong together
    at all is :func:`_validate_volume_sequence_bases`, which :func:`join_volumes`
    runs first, so the parts here are all in one scheme.
    """
    byte_slices = _byte_slice_set(paths)
    # Completeness is gated on every path being a part, unlike the base check.
    # Checking anyway would mean a caller joining arbitrary files, one of which
    # happens to be named `foo.zip.002`, is newly refused as an incomplete set — and
    # `[stub.exe, vol.exe.001, vol.exe.002]` would change meaning. Parts that are
    # named must agree on a base however many strays sit between them, which is why
    # that check is not gated the same way.
    if byte_slices is None:
        return
    pattern = _VOLUME_SCHEMES[byte_slices.scheme]
    numbered = [_part_number(pattern, path.name) for path in paths]
    first = _first_part_number(byte_slices.scheme, numbered)
    if numbered != list(range(first, first + len(numbered))):
        raise TruncatedError(
            _byte_slice_sequence_error(byte_slices.base, numbered, first=first)
        )


def _first_part_number(scheme: int, numbered: Sequence[int]) -> int:
    """The number a set's first part carries: 1, or 0 for a split set that has a part 0.

    7-Zip numbers its slices from ``.001``. GNU ``split -d`` numbers from ``00``
    unless told ``--numeric-suffixes=1``, so ``x.tar.gz.part00`` is the first part of
    a real split set.
    """
    return 0 if scheme == _SPLIT_PART_SCHEME and 0 in numbered else 1


@dataclass(frozen=True)
class _ByteSliceSet:
    """The scheme and base of a sequence whose every name is one byte-slice part."""

    scheme: int
    base: str


def _byte_slice_set(paths: Sequence[PurePath]) -> _ByteSliceSet | None:
    """The byte-slice scheme every name in ``paths`` is a part of, or ``None``.

    ``None`` when any name is not a numbered or split part, or when the names are not
    all in one scheme (:func:`_validate_volume_sequence_bases` refuses that).
    """
    found: _ByteSliceSet | None = None
    for path in paths:
        classified = _volume_scheme_and_base(path.name)
        if classified is None or classified[0] not in _BYTE_SLICE_SCHEMES:
            return None
        scheme, base = classified
        if found is None:
            found = _ByteSliceSet(scheme, base)
        elif found.scheme != scheme:
            return None
    return found


def _lone_first_split_part(path: Path) -> ResolvedSource | None:
    """A first split part found alone (``x.tar.gz.part01``, or ``.part00``), as the
    start of the file that was cut: read under the base name, as a joined set is, and
    marked as byte slices, so that a TAR walk that ends with no end-of-archive marker
    names it. ``None`` for any other name."""
    match = _SPLIT_PART_RE.match(path.name)
    if match is None or int(match.group("part")) > 1:
        return None
    path.stat()
    name = _joined_name(source_name(path), path.name, _SPLIT_PART_SCHEME)
    return ResolvedSource(
        ArchiveSource.for_volumes(join_volumes([path]), name=name, byte_slices=True),
        name,
        1,
    )


def _joined_name(name: str | None, first_part: str, scheme: int) -> str | None:
    """The name a joined byte-slice set is read under, from its first part's ``name``.

    A split set (``lean.tar.gz.part01`` …) is read as the file that was cut,
    ``lean.tar.gz``: its name is what detection's extension step and a single-file
    member's name read, and ``.part01`` names neither. ``name`` is the first part's
    full name (a path, or an ``OpenFile``'s remote path) and ``first_part`` its last
    component, whose marker is dropped. A numbered set keeps its first part's name:
    its base is always ``.7z`` / ``.zip`` / ``.exe``, which the readers already
    handle with the suffix on (the 7z reader strips it for a member's name).
    """
    match = _SPLIT_PART_RE.match(first_part)
    if (
        scheme != _SPLIT_PART_SCHEME
        or name is None
        or match is None
        or not name.endswith(first_part)
    ):
        return name
    return name[: len(name) - len(first_part) + match.end("base")]


# Added to the refusal of a lone ``OpenFile`` whose name or headers say it is one part of
# a set. archivey never searches a remote folder for the other parts (maintainer ruling,
# 2026-11-11, in ``_resolve_single``), so the caller is told the one way to read the set.
REMOTE_VOLUMES_AS_LIST = (
    "Pass the volume parts as a list of OpenFile objects, in order: archivey does not "
    "look for the other parts of a remote archive."
)


def incomplete_lone_byte_slice_error(
    archive_name: str | None,
    *,
    remote: bool = False,
    numbered: bool = True,
    split: bool = True,
) -> TruncatedError | None:
    """``TruncatedError`` when ``archive_name`` is a numbered or split volume part
    that is not the first, or a first one read remotely.

    Discovery returns ``None`` for a single matching file, so a lone later
    ``name.7z.002`` / ``name.zip.002`` / ``name.exe.002`` would otherwise fall through
    to detection and surface as ``CorruptionError``, and a lone ``name.tar.gz.part03``
    likewise. The missing parts are a truncated set. A lone first part is read as the
    start of the cut file instead, except a remote one, whose set nothing looked for.
    ``numbered`` and ``split`` say which of the two schemes to refuse: callers turn
    ``numbered`` off when ``format=`` names a format other than ZIP or 7z, and ``split``
    off whenever ``format=`` names one, because that format is honoured or refused as a
    conflict, not reported as a missing volume. ``remote`` (a lone ``OpenFile``, which
    is never searched) adds :data:`REMOTE_VOLUMES_AS_LIST`.
    """
    if not archive_name:
        return None
    filename = Path(archive_name).name
    match = _NUMBERED_VOLUME_RE.match(filename) if numbered else None
    if match is None and split:
        match = _SPLIT_PART_RE.match(filename)
    if match is None:
        return None
    base = match.group("base")
    part = int(match.group("part"))
    if not remote and (part <= 1 if match.re is _SPLIT_PART_RE else part == 1):
        # A lone first part (``.part1``, ``.part0`` as ``split -d`` numbers, or
        # ``.001``) is read as the start of the file that was cut (maintainer
        # ruling, 2026-12-20): what it holds is listed, and reading past it raises
        # where the bytes end. A file merely named like a part then reads with no
        # error. A format that keeps its index at the end (7z) fails at open. A
        # remote part is still refused: nothing looked for the rest of its set, and
        # the refusal names the one way to read it, as a list.
        return None
    if match.re is _SPLIT_PART_RE:
        # Spelled as the name was, padding and all, as ``split`` numbers its parts.
        def part_name(n: int) -> str:
            return _predicted_volume_name(_SPLIT_PART_SCHEME, filename, n)
    else:

        def part_name(n: int) -> str:
            return f"{base}.{n:03d}"

    # The part number comes from the name alone, so it must not size the list: a
    # lone ``a.zip.999999`` spelling out every earlier part would build a ~14 MB
    # message. Only the prefix worth printing is enumerated, the same cap
    # :func:`_byte_slice_sequence_error` uses, and the rest is a count.
    earlier = part - 1
    missing = [part_name(n) for n in range(1, min(earlier, _MAX_ENUMERATED_PARTS) + 1)]
    if earlier > _MAX_ENUMERATED_PARTS:
        missing.append(f"… ({earlier} earlier parts in total)")
    if part < _MAX_VOLUME_PART:
        # At the cap the successor is a name the pattern refuses, so it is not named.
        missing.append(part_name(part + 1))
        missing_text = ", ".join(missing) + ", …"
    else:
        missing_text = ", ".join(missing)
    message = (
        f"Incomplete multi-volume set for {base}: "
        f"found part {part} only; missing {missing_text}"
    )
    if remote:
        # After ``missing_text``, which ends in an ellipsis: a semicolon, not a stop.
        message += f"; {REMOTE_VOLUMES_AS_LIST[0].lower()}{REMOTE_VOLUMES_AS_LIST[1:]}"
    return TruncatedError(message)


def join_volumes(paths: Sequence[Path]) -> ConcatenatedFile:
    """Concatenate an ordered volume set into one seekable file-like object."""

    if not paths:
        raise _UsageValueError("volume path sequence must not be empty")
    # Both checks are on names alone, and run for every scheme: a sequence naming two
    # archives is refused whatever they are named, and the numbering is then checked
    # where there is one.
    _validate_volume_sequence_bases(paths)
    _validate_byte_slice_completeness(paths)
    return ConcatenatedFile(paths)


def _stitched_tar_volumes(
    joined: ConcatenatedFile,
    *,
    byte_slices: bool,
    progress: SourceReadReporter | LocalPartsReporter | None = None,
) -> ConcatenatedFile | None:
    """``joined`` read as a GNU tar multi-volume set (``tar -M``), with the headers
    between volumes dropped; ``None`` when it is not one.

    Reads the first block of the first two volumes, and when they are such a set, the
    first blocks of every volume and the end of the last
    (:func:`~archivey.internal.backends.tar.multivolume.stitch_volumes`). Closes
    ``joined`` when it returns a stitched set, and when the set does not hold
    together. ``byte_slices``: the volumes are named as the parts of one cut file,
    which a set with no ``M`` header is read as (the same bytes, since nothing is
    dropped). ``progress`` is told of each read (:meth:`ReportReads.of_joining`).
    """
    # Imported here: the layout is the TAR backend's, and most sets are not TAR.
    from archivey.internal.backends.tar.multivolume import stitch_volumes

    def read_at(offset: int, n: int) -> bytes:
        joined.seek(offset)
        data = joined.read(n)
        if progress is not None and data:
            progress.read(offset + len(data), len(data))
        return data

    names = [
        item.name if isinstance(item, Path) else source_name(item) or f"part {n}"
        for n, item in enumerate(joined.volume_items, start=1)
    ]
    try:
        found = stitch_volumes(
            read_at, joined.volume_ranges, names, needs_continuation=byte_slices
        )
        if found is None:
            joined.seek(0)
            return None
        stitched = ConcatenatedFile(joined.volume_items, stitched_tar=found)
    except BaseException:
        joined.close()
        raise
    joined.close()
    return stitched


OpenSourceInput = SourceItem | SourceSequence


@dataclass(frozen=True)
class ResolvedSource:
    """The one source detection and the backend read, plus multi-volume metadata."""

    source: ArchiveSource
    archive_name: str | None
    volume_count: int
    #: What reported the reads that joined the volumes, for the source's own reports to
    #: go on from (:meth:`ArchiveSource.report_reads`).
    reported: SourceReadReporter | None = None


@dataclass(frozen=True)
class ReportReads:
    """Where an opening call reports its source's reads (``on_source_read``)."""

    callback: OnSourceRead
    step: int
    nest_level: int

    def of_joining(
        self,
        joined: ConcatenatedFile,
        name: str | None,
        remote: Sequence[RangeSource] = (),
    ) -> tuple[SourceReadReporter, SourceReadReporter | LocalPartsReporter | None]:
        """A reporter for the reads that look at the parts of ``joined``, before there
        is an :class:`ArchiveSource`, and what those that are not requests report to."""
        reporter = SourceReadReporter(
            self.callback, name, joined.size, self.step, self.nest_level
        )
        return reporter, report_parts(reporter, joined, remote)


def _coerce_path_or_stream(
    item: object, ranges: _RangeSources | None = None
) -> Path | BinaryIO:
    """One element of a volume list, as a part :class:`ConcatenatedFile` can join.

    A ``str`` becomes a :class:`~pathlib.Path`, an ``OpenFile`` becomes a range source
    opened through ``ranges``, and a binary stream passes through. Anything else is
    refused as a source type archivey does not take.
    """
    if ranges is not None and is_open_file(item):
        return cast("BinaryIO", ranges.open(item))
    if isinstance(item, (str, Path)):
        check_path_not_empty(item, call="open_archive()")
        refuse_url_string(item)
        return Path(item)
    # A caller stream goes into the join as it is: ``ConcatenatedFile`` gathers short
    # reads itself and never closes a stream part, and the source over the join bounds.
    raise_if_text_stream(item)
    if not is_stream(item):
        reject_source(item)
    raise_if_closed_source(item)
    return item


def is_source_sequence(source: object) -> TypeGuard[Sequence[object]]:
    """Whether ``source`` is a list of volumes rather than one source.

    Narrows to ``Sequence[object]``, not ``Sequence[SourceItem]``: the elements are
    not checked here. Each one is checked where it is used, by
    :func:`_coerce_path_or_stream` or :func:`_resolve_single`. The byte-buffer types
    are excluded because they are sequences of ``int``, never of sources; they reach
    the single-source refusal and are named there. The parameter is ``object`` because
    the caller's value arrives unchecked, byte buffers included.
    """
    if isinstance(source, (str, Path, bytes, bytearray, memoryview)):
        return False
    if is_stream(source):
        return False
    return isinstance(source, Sequence)


class _RangeSources:
    """The range sources one volume list opens, over one window pool.

    The pool is per reader, not per volume (``dev-docs/topics/remote-archives.md``),
    so every ``OpenFile`` of the list draws on it. The joined set never closes a
    stream part, so the source over it closes these (:meth:`close_all`).
    """

    def __init__(self, max_read_through: int) -> None:
        self._pool = WindowPool()
        self._max_read_through = max_read_through
        self.opened: list[RangeSource] = []

    def open(self, of: object) -> RangeSource:
        ranged = RangeSource.from_open_file(
            of,
            pool=self._pool,
            max_read_through=self._max_read_through,
        )
        self.opened.append(ranged)
        return ranged

    def close_all(self) -> None:
        for ranged in self.opened:
            ranged.close()


def resolve_source(
    source: OpenSourceInput,
    *,
    discover_volumes: bool = True,
    max_read_through: int = DEFAULT_MAX_READ_THROUGH,
    pipe: bool = False,
    report: ReportReads | None = None,
) -> ResolvedSource:
    """Turn ``source`` into the one :class:`ArchiveSource` every later step reads.

    This is the boundary every archive source crosses on its way to detection and a
    backend: whatever the caller passed, what comes out carries full-count reads, the
    ownership rule (archivey closes what it built, never the caller's object), bounded
    reads and the cheap facts. A volume list becomes one source over a
    :class:`ConcatenatedFile`, which gathers each caller stream in it to the full count
    and borrows it.

    The caller must close the returned source. A path source opens nothing until it is
    read, so resolving one only to inspect it costs no descriptor.

    ``discover_volumes=False`` (``ArchiveyConfig.discover_volumes``) reads a path as
    the one file it names, never as a part of a set found beside it.

    An ``fsspec.core.OpenFile`` (alone or in a list) is read by range through the fetch
    planner (:mod:`archivey.internal.remote`), whose read-through distance is
    ``max_read_through`` (``ArchiveyConfig.max_read_through``).

    ``pipe`` (``open_pipe()``) reads a caller's stream, or fsspec's
    decompressing file, through a :class:`~archivey.internal.source.PipeView`, so
    resolving it never seeks it or measures it by decoding. ``open_archive`` refuses a
    list of parts under ``pipe`` before calling this.

    ``report`` is told of the reads made here, to join volumes. The caller still sets up
    the source's own reports, from ``ResolvedSource.reported`` on.
    """
    if is_source_sequence(source):
        raw_items = list(source)
        if not raw_items:
            raise _UsageValueError("source sequence must not be empty")
        if len(raw_items) == 1:
            return _resolve_single(
                raw_items[0],
                discover_volumes=discover_volumes,
                max_read_through=max_read_through,
                pipe=pipe,
                report=report,
            )
        return _resolve_volume_list(raw_items, max_read_through, report)
    return _resolve_single(
        source,
        discover_volumes=discover_volumes,
        max_read_through=max_read_through,
        pipe=pipe,
        report=report,
    )


def _part_name(raw: object, item: Path | BinaryIO) -> PurePath | None:
    """The name the volume-sequence checks read for one part, or ``None``.

    A path is its own name and an ``OpenFile`` has its remote path as archivey shows
    it: without credentials, and for HTTP(S) without the query that holds a URL's
    signature. A caller's stream has no name to check. A URL that names its file
    only in the query (``https://host/dl?file=x.zip.001``) keeps no part number
    once the query is dropped, so a gap in a list of such URLs is not caught by
    name: the query stays out because a signed URL keeps its secret there.
    """
    if isinstance(item, Path):
        return item
    if is_open_file(raw):
        return PurePosixPath(open_file_name(raw))
    return None


def _resolve_volume_list(
    raw_items: Sequence[object], max_read_through: int, report: ReportReads | None
) -> ResolvedSource:
    """Join the two or more parts the caller listed.

    The range sources opened for ``OpenFile`` parts close with the returned source,
    or here if joining fails.
    """
    ranges = _RangeSources(max_read_through)
    try:
        items = [_coerce_path_or_stream(item, ranges) for item in raw_items]
        paths = [item for item in items if isinstance(item, Path)]
        named: list[PurePath] = []
        if len(paths) == len(items):
            joined = join_volumes(paths)
            named = list(paths)
        else:
            # Parts on an fsspec file system have names too, and the checks read only
            # names: a remote set with a gap is refused as a local one is. A list
            # holding a caller's stream has no name to check.
            names = [
                _part_name(raw, item)
                for raw, item in zip(raw_items, items, strict=True)
            ]
            if all(name is not None for name in names):
                named = [name for name in names if name is not None]
                _validate_volume_sequence_bases(named)
                _validate_byte_slice_completeness(named)
            joined = ConcatenatedFile(items)
        # Only a list whose every name is a part of one byte-slice set is one cut
        # file; the checks above have then held it to 1..N (or 0..N-1).
        byte_slices = _byte_slice_set(named) if named else None
        name = source_name(items[0])
        if byte_slices is not None:
            name = _joined_name(name, named[0].name, byte_slices.scheme)
        reported, progress = (
            (None, None)
            if report is None
            else report.of_joining(joined, name, ranges.opened)
        )
        # A GNU tar multi-volume set is one archive once the headers between its
        # volumes are dropped.
        stitched = _stitched_tar_volumes(
            joined, byte_slices=byte_slices is not None, progress=progress
        )
    except BaseException:
        ranges.close_all()
        raise
    archive_source = ArchiveSource.for_volumes(
        joined if stitched is None else stitched,
        name=name,
        byte_slices=byte_slices is not None or stitched is not None,
    )
    if ranges.opened:
        archive_source.on_close(ranges.close_all)
        archive_source.adopt_remote(tuple(ranges.opened))
    return ResolvedSource(archive_source, name, len(items), reported)


def _resolve_single(
    source: object,
    *,
    discover_volumes: bool,
    max_read_through: int,
    pipe: bool,
    report: ReportReads | None = None,
) -> ResolvedSource:
    """Resolve one source, which may still turn out to be part of a volume set.

    An ``OpenFile`` is read by range, or through fsspec's decompression when it
    has a ``compression``, and is never searched for other volumes. A path is a
    directory, a part of a set found beside it, or one file. Anything else must be a
    binary stream, which is wrapped as it is.
    """
    if is_open_file(source):
        if open_file_compression(source) is not None:
            # fsspec decompresses: the archive is the decompressed stream. archivey
            # opened it and the file under it, and so closes both. Its name has no
            # volume siblings: the parts of a split archive are not compressed one by
            # one.
            decoded, raw = open_decompressed(source)
            try:
                opened = ArchiveSource.for_fsspec_decompressed(
                    decoded, raw, FsspecDecompressed.of(source), pipe=pipe
                )
            except BaseException:
                try:
                    decoded.close()
                finally:
                    raw.close()
                raise
            return ResolvedSource(opened, open_file_name(source), 1)
        # Never searched for other volumes, whatever ``discover_volumes`` says
        # (maintainer ruling, 2026-11-11): listing a remote folder depends on the
        # store's permissions (S3), an HTTP server often has no index page and
        # parsing one is fragile, and nothing bounds what a search costs. The
        # caller passes a remote set as a list of ``OpenFile`` objects instead, and
        # an open that finds a part missing says so (``REMOTE_VOLUMES_AS_LIST``).
        ranged = RangeSource.from_open_file(
            source, pool=WindowPool(), max_read_through=max_read_through
        )
        return ResolvedSource(ArchiveSource.for_range_source(ranged), ranged.name, 1)
    if isinstance(source, (str, Path)):
        check_path_not_empty(source, call="open_archive()")
        refuse_url_string(source)
        path = Path(source)
        if path.is_dir():
            return ResolvedSource(ArchiveSource.for_path(path), str(path), 1)
        siblings = discover_volume_siblings(path) if discover_volumes else None
        if siblings is not None:
            # Numbered and split parts are byte slices, so they are joined into one
            # stream. RAR keeps the path of the first volume present instead: unrar
            # walks the set itself and needs the sibling files on disk.
            name = source_name(siblings[0])
            if is_spanned_zip_set(siblings):
                # Joined like numbered parts, under the name of the ``.zip``, which
                # is the set's name to ``zip`` and ``unzip``.
                name = source_name(siblings[-1])
                return ResolvedSource(
                    ArchiveSource.for_volumes(join_volumes(siblings), name=name),
                    name,
                    len(siblings),
                )
            if is_arj_set(siblings) or is_cab_set(siblings):
                return ResolvedSource(
                    ArchiveSource.for_volumes(ConcatenatedFile(siblings), name=name),
                    name,
                    len(siblings),
                )
            byte_slices = _byte_slice_set(siblings)
            if byte_slices is not None:
                name = _joined_name(name, siblings[0].name, byte_slices.scheme)
                # ``tar -M`` writes volumes under any names, ``x.tar.part1`` too.
                joined = join_volumes(siblings)
                reported, progress = (
                    (None, None) if report is None else report.of_joining(joined, name)
                )
                joined = (
                    _stitched_tar_volumes(joined, byte_slices=True, progress=progress)
                    or joined
                )
                return ResolvedSource(
                    ArchiveSource.for_volumes(joined, name=name, byte_slices=True),
                    name,
                    len(siblings),
                    reported,
                )
            return ResolvedSource(
                ArchiveSource.for_path(siblings[0], volume_count=len(siblings)),
                name,
                len(siblings),
            )
        if discover_volumes and (first := _lone_first_split_part(path)) is not None:
            return first
        if _byte_slice_set([path]) is not None:
            # A lone later numbered or split part is refused by name before anything is
            # read, as an incomplete set. A part that is not there at all is a missing
            # file, not "found part 3 only". ``stat`` raises what the OS says (ENOENT,
            # EACCES, ELOOP) with the path as ``filename``; ``exists()`` would turn all
            # of them into a false "does not exist".
            path.stat()
        return ResolvedSource(ArchiveSource.for_path(path), source_name(path), 1)
    if not is_stream(source):
        # str/Path are handled above, so anything left that is not a stream is a
        # source type archivey does not take. ``reject_source`` is NoReturn, which
        # is what keeps ``source`` narrowed to ``BinaryIO`` below.
        reject_source(source)
    archive_source = ArchiveSource.for_stream(source, pipe=pipe)
    return ResolvedSource(archive_source, source_name(archive_source), 1)
