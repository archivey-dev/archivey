"""Where ``extract`` writes when ``-d`` names no destination.

:func:`resolve_smart_dest` picks the current directory or a new wrapper folder named
after the archive, so an archive with many top-level entries does not scatter them in
the current directory (a "tarbomb"). It decides from the names a cheap index gives,
and never reads the whole archive to find them; where it could not tell, the plan
says so and :mod:`archivey.cli.hoist` settles it after the extraction.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from archivey.cli.sources import (
    is_safe_url_stem,
)
from archivey.paths import numbered_name
from archivey.reader import ForwardArchiveReader
from archivey.types import (
    ArchiveFormat,
    ArchiveMember,
    ContainerFormat,
    MemberFilter,
)


@dataclass(frozen=True)
class UrlName:
    """The file name a URL argument gives the smart extraction folder.

    Kept apart from a local ``Path``: the name is the URL's last path segment as typed
    (:func:`~archivey.cli.sources.url_file_name`), so it can hold a ``\\`` or a ``:``
    that a ``Path`` would read as structure.
    """

    name: str


def _archive_stem(archive: Path | UrlName, *, format: ArchiveFormat) -> str:
    """Stem used for the smart enclosing directory.

    Prefer the format's canonical extension (covers ``.tar.Z``, ``.tzst``, …); fall
    back to stripping a final suffix and a remaining ``.tar``. Never return empty,
    ``.`` or ``..``: the result becomes a destination path, so an empty stem (a file
    named exactly ``.tar.gz``) or ``.`` (``..zip``) would splatter into the cwd, and
    ``..`` (``...zip``, ``...tar.gz``) would write into the parent directory. Those
    names give ``"archive"`` instead. A stem from a URL must also be one safe local
    segment (:func:`~archivey.cli.sources.is_safe_url_stem`), or it is ``"archive"``.
    """
    stem = _safe_stem(_strip_extension(archive.name, format=format))
    if isinstance(archive, UrlName) and not is_safe_url_stem(stem):
        return "archive"
    return stem


def _strip_extension(name: str, *, format: ArchiveFormat) -> str:
    ext = format.file_extension()
    if ext:
        suffix = f".{ext}"
        if name.lower().endswith(suffix.lower()):
            return name[: -len(suffix)]
    stem, suffix = _split_suffix(name)
    if suffix:
        stem, suffix = _split_suffix(stem)
        if suffix.lower() != ".tar":
            stem += suffix
    return stem


def _split_suffix(name: str) -> tuple[str, str]:
    """Split ``name`` into stem and final suffix, the same on every Python version.

    ``pathlib`` changed in 3.14 to skip all leading dots before looking for a suffix
    (``Path("...bin").suffix`` is ``".bin"`` up to 3.13 and ``""`` from 3.14), so it
    would name the wrapper folder differently by interpreter. This keeps the 3.11-3.13
    rule: a suffix starts at the last dot, which is not the first or last character.
    """
    i = name.rfind(".")
    if 0 < i < len(name) - 1:
        return name[:i], name[i:]
    return name, ""


def _safe_stem(stem: str) -> str:
    """``stem``, or ``"archive"`` when it is not a usable single-segment name."""
    return "archive" if stem in ("", ".", "..") else stem


def _top_level_names(members: list[ArchiveMember]) -> set[str]:
    """The first segment of each member name, as stored: the top-level entries the
    archive holds, before the name policy may respell them (see
    :func:`_written_as_stored`)."""
    tops: set[str] = set()
    for member in members:
        name = member.name.strip("/")
        if not name:
            continue
        tops.add(name.split("/", 1)[0])
    return tops


def _enclosing_dir(archive: Path | UrlName, *, format: ArchiveFormat) -> Path:
    """The wrapper folder named after the archive: a name nothing has yet.

    The CLI picks this folder on the user's behalf, so it is always one this run
    creates. Anything already at the stem name (a directory, a file, a symlink,
    dangling or live) makes the name taken under every overwrite policy, and the
    next free ``stem (N)`` is used, or ``archive (N)`` when that is too long. A user who
    wants to extract into an existing directory, or through a link, names it with
    ``-d``. Probes use ``lexists`` so a dangling link counts as present, matching
    :func:`free_name`.
    """
    dest = Path(_archive_stem(archive, format=format))
    if not os.path.lexists(dest):
        return dest
    return free_name(dest, is_dir=True) or spare_name(Path("."))


def same_entry(a: Path, b: Path) -> bool:
    """Whether ``a`` and ``b`` name the same entry on disk, which the spelling cannot
    tell on a case-insensitive filesystem (``FILE`` and ``file``). False when either
    cannot be stat'ed, as when nothing is at it."""
    try:
        return os.path.samestat(os.lstat(a), os.lstat(b))
    except OSError:
        return False


def free_name(dest: Path, *, is_dir: bool, reuse: Path | None = None) -> Path | None:
    """First free ``name (N)``, spelled as extraction spells its renames, or ``None``
    when the filesystem takes no such name: a name near its length limit has no room
    for the number. The entry ``reuse`` counts as free: the caller moves it out of the
    way first."""
    n = 1
    while True:
        candidate = dest.parent / numbered_name(dest.name, n, is_dir=is_dir)
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            return candidate
        except OSError:
            return None  # ``lexists`` would call this name free
        if reuse is not None and same_entry(candidate, reuse):
            return candidate
        n += 1


def spare_name(parent: Path) -> Path:
    """A free name in ``parent`` for a folder whose own name has no room for a number."""
    dest = parent / "archive"
    return free_name(dest, is_dir=True) or dest


def smart_dest(
    archive: Path | UrlName,
    *,
    format: ArchiveFormat,
    members: list[ArchiveMember],
) -> Path:
    """Anti-tarbomb dest from an indexed member list (tops may already be filtered)."""
    if format.container == ContainerFormat.RAW_STREAM:
        return Path(".")
    tops = _top_level_names(members)
    if len(tops) <= 1:
        return Path(".")
    return _enclosing_dir(archive, format=format)


@dataclass(frozen=True)
class SmartDestPlan:
    """Where to extract, and whether a post-extract single-root hoist may run."""

    target: Path
    may_hoist: bool


def resolve_smart_dest(
    reader: ForwardArchiveReader,
    archive: Path | UrlName,
    *,
    pred: Callable[[ArchiveMember], bool] | None,
    name_typed: bool,
    rename: MemberFilter | None = None,
) -> SmartDestPlan:
    """Choose the default dest without forcing a streaming metadata pass.

    ``rename`` is the extraction's ``filter=``: the choice goes by the names it writes.

    - Single-file / raw-stream → cwd, where ``--overwrite`` applies to a file of its
      name: that name comes from the one the operator typed. When it does not
      (``name_typed`` false: stdin), the rules below hold.
    - Indexed archive → tops on the **filtered** member set (wrap / cwd). A single
      top whose name exists in the cwd, or that extraction may write under another
      spelling (:func:`_written_as_stored`), is extracted into a new wrapper and
      hoisted, as below, so the operator's entry is never replaced. So is a set of
      more than one member that holds a link, and one with a rooted member name
      (:func:`_is_rooted_name`), before ``rename``.
    - No cheap index (tar, an archive read from a pipe, …) → always a new
      ``./<stem>/``, then :func:`archivey.cli.hoist.maybe_hoist_single_root` may lift
      a single extracted top entry to cwd.
    """
    fmt = reader.format
    if fmt.container == ContainerFormat.RAW_STREAM and name_typed:
        return SmartDestPlan(Path("."), may_hoist=False)

    indexed = reader.members_report_if_available()
    if indexed is None:
        # The wrapper is always new, so its content is all this run's.
        return SmartDestPlan(_enclosing_dir(archive, format=fmt), may_hoist=True)

    members = [m for m in indexed if pred is None or pred(m)]
    # On the names before ``rename``: extraction drops a root before it runs the filter,
    # so ``C:/a/x`` loses ``a`` to one stripped folder there, and ``C:`` here.
    rooted = any(_is_rooted_name(m.name) for m in members)
    if rename is not None:
        members = [m for m in map(rename, members) if m is not None]
        rooted = rooted or any(_is_rooted_name(m.name) for m in members)
    target = smart_dest(archive, format=fmt, members=members)
    tops = _top_level_names(members)
    if target == Path(".") and (
        any(_may_land_on_existing(top) for top in tops)
        # The policy escapes every ``%`` of a name once any other character of it
        # needs escaping: ``100%/ok.txt`` stays ``100%`` but ``100%/a?b`` becomes
        # ``100%25/a%3Fb``, so one top-level name can land as two.
        or any("%" in top for top in tops)
        or rooted
        # A hard link to a symlink member is written as that symlink, so it counts.
        or (len(members) > 1 and any(m.is_link for m in members))
    ):
        # The single root's name is taken in the cwd, or extraction may write it under
        # another spelling that is. Extracting straight into the cwd would apply
        # ``--overwrite`` to the operator's entries there; the hoist gives the root a
        # free name, and judges from what is on disk, so extract into a new wrapper
        # and hoist.
        #
        # A rooted name (``C:/a``, ``\\host\share\a``) loses its root when a policy
        # other than STRICT extracts it, so its top-level name is not the one
        # :func:`_top_level_names` sees, and several of them can land at the top of the
        # cwd. A link is checked by the library against the destination, which here
        # would be the cwd: ``top/up -> ..`` stays inside it and lets
        # ``top/up/.ssh/authorized_keys`` write into the operator's ``.ssh``. In the
        # wrapper the same link is judged by the hoist's walk
        # (:func:`archivey.cli.hoist._links_stay_inside`), which keeps the tree in the
        # wrapper. A lone link has no later member to write through it, and the library
        # keeps its target inside the cwd, so it still extracts straight there.
        return SmartDestPlan(_enclosing_dir(archive, format=fmt), may_hoist=True)
    return SmartDestPlan(target, may_hoist=False)


def _is_rooted_name(name: str) -> bool:
    """Whether ``name`` starts with a root that extraction may drop: a ``/`` or ``\\``,
    or a drive letter with a separator after it. A loose test on purpose: a false
    match only sends the archive through the wrapper."""
    return name[:1] in ("/", "\\") or (name[1:2] == ":" and name[2:3] in ("/", "\\"))


# Characters the library's name policy does not write as stored: it escapes them as
# ``%XX``, writes ``\`` as ``/``, or refuses the member (``:`` always; a ``\``, a
# control character or a non-UTF-8 byte under STRICT). A ``%`` is escaped as ``%25``
# when another character of the same member name is escaped.
_REWRITTEN_CHARS = frozenset('<>:"|?*\\%')


def _written_as_stored(name: str) -> bool:
    """Whether extraction surely writes the top-level ``name`` under that spelling.

    A conservative stand-in for the library's name policy, which the CLI cannot
    import: ``False`` for anything that policy may rewrite (a trailing dot or space,
    a character Windows refuses, a control or other non-printable character, a byte
    that is not UTF-8), and for some names it writes as stored too."""
    return (
        name.isprintable()
        and not name.endswith((".", " "))
        and _REWRITTEN_CHARS.isdisjoint(name)
    )


def _may_land_on_existing(name: str) -> bool:
    """Whether extracting the top-level ``name`` into the cwd may land on an entry
    already there, under its own spelling or one the name policy may write instead.

    For a name not written as stored (:func:`_written_as_stored`), each cwd entry is
    compared with the name after undoing what the policy may do to it. Both sides are
    taken as the UTF-8 bytes the policy escapes (:func:`_utf8`), the entry's ``%XX``
    escapes are turned back into the bytes they stand for (``%25`` into ``%``), a ``\\``
    ends the top level, as it is written as ``/``, and trailing dots and spaces are
    dropped from both sides. The entry is also compared as it is, for a ``%`` the policy
    left alone. An entry that matches only when case is ignored counts when the cwd
    folds case (:func:`_cwd_folds_case`). The comparison is loose on purpose: a false
    match only sends the archive through the wrapper, while a missed one lets
    ``--overwrite`` touch the operator's entry."""
    if os.path.lexists(name):
        return True
    if _written_as_stored(name):
        return False
    stem = _canonical(_utf8(name.split("\\", 1)[0])).rstrip(". ")
    try:
        entries = os.listdir(".")
    except OSError:
        return True  # the cwd could not be listed: take the safe route
    for entry in entries:
        raw = _utf8(entry)
        for spelling in {_canonical(raw), _canonical(_ESCAPE.sub(_byte, raw))}:
            spelling = spelling.rstrip(". ")
            if spelling == stem or (
                spelling.casefold() == stem.casefold() and _cwd_folds_case(entry)
            ):
                return True
    return False


_ESCAPE = re.compile(rb"%([0-9A-Fa-f]{2})")


def _byte(match: re.Match[bytes]) -> bytes:
    return bytes([int(match[1], 16)])


def _utf8(name: str) -> bytes:
    """``name`` as the UTF-8 bytes the name policy escapes: a surrogate in
    U+DC80-U+DCFF stands for the byte it was read from (``surrogateescape``), and any
    other lone surrogate is encoded as its own three bytes (``surrogatepass``)."""
    return b"".join(
        ch.encode(
            "utf-8",
            "surrogateescape" if "\udc80" <= ch <= "\udcff" else "surrogatepass",
        )
        for ch in name
    )


def _canonical(raw: bytes) -> str:
    """``raw`` read back as a name, so two spellings of the same bytes compare equal."""
    return raw.decode("utf-8", "surrogateescape")


def _cwd_folds_case(entry: str) -> bool:
    """Whether the cwd entry ``entry`` is also found under its case flipped, as on a
    case-insensitive filesystem. Errs towards ``True`` when both spellings exist."""
    flipped = entry.swapcase()
    return flipped != entry and os.path.lexists(flipped)
