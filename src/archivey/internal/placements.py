"""Which result of an extraction run owns each file the run put on disk.

The run's report says what happened to each member. This record answers a different
question: which write owns the directory entry at a destination now. The two differ
under ``ExtractionPolicy.TRUSTED``, where an earlier result keeps its path after a
later member replaced its file, so the report cannot tell the coordinator who owns
a file.

Claims are kept by collision key (the coordinator's ``_collision_key``: the parent
resolved, the name folded unless TRUSTED) and by the claimed file's identity on disk
(``st_dev``, ``st_ino``). The filesystem decides whether two spellings reach the same
entry: :meth:`Placements.owner` asks it, and :meth:`Placements.land` retires the claim
of the file a landing replaced, so a stale claim never answers for a file that is gone.

Paths are compared as spelled (``os.fspath``), never with ``Path`` equality:
``WindowsPath`` equality folds case, and a case variant of a claimed name is one of
the spellings this record has to keep apart.
"""

from __future__ import annotations

import ntpath
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from archivey.internal.filters import collision_key
from archivey.internal.long_paths import long_path
from archivey.types import ExtractionPolicy

_FileId = tuple[int, int]
_FoldedEntryKey = tuple[str, int, int]


@dataclass(eq=False)
class Tenants:
    """The results of earlier members that share one directory entry with a claim's
    file (``Claim.tenants``).

    Held as a tree: a claim that takes over a dead claim's entry adopts its whole
    group in O(1), however many results it holds, so an archive that kills the
    same entry's claim once per member costs linear work. Every result in it shares
    the entry, so one look at the entry settles all of them.
    """

    indices: list[int] = field(default_factory=list)
    adopted: list[Tenants] = field(default_factory=list)

    def add(self, index: int) -> None:
        self.indices.append(index)

    def adopt(self, other: Tenants) -> None:
        if other is not self and (other.indices or other.adopted):
            self.adopted.append(other)

    def __iter__(self) -> Iterator[int]:
        seen: set[int] = set()
        stack: list[Tenants] = [self]
        while stack:
            group = stack.pop()
            if id(group) in seen:
                continue
            seen.add(id(group))
            yield from group.indices
            stack.extend(group.adopted)


@dataclass(frozen=True)
class Claim:
    """A destination claimed by a member written this run, with the index of that
    member's result. A later ``REPLACE`` onto the destination revises that result.

    ``physical`` is where the claimed file was when it was claimed, with every parent
    resolved. The key is taken from it, and a collision is routed to it. ``path`` can
    run through a caller's symlink that a later member replaces, so it can stop naming
    that file. ``key`` is the collision key it was claimed under. ``tenants`` are the
    results of earlier members whose file this one replaced under another key (a
    case variant under TRUSTED): they keep their EXTRACTED result while the entry
    holds this file. When the claim dies it becomes an orphan
    (``Placements.orphans``), for the caller to settle its result and its tenants
    against what is on disk. A later landing takes the group over rather than
    copying it.
    """

    path: Path
    result_index: int
    physical: Path
    key: str
    tenants: Tenants = field(default_factory=Tenants, compare=False)


def _same_spelling(a: Path, b: Path) -> bool:
    return os.fspath(a) == os.fspath(b)


@dataclass
class Placements:
    """The live claims of one run, by collision key and by file identity.

    A claim is live while ``by_key`` holds it under its own key. The identity index
    is filled lazily: a claim waits in ``_unindexed`` until the first identity lookup
    after it was made, so a run into an empty destination costs no ``lstat``. An
    identity hit is checked again against the claimed path, as an inode can be reused
    once its file is gone.

    One inode can hold several claims, because an archive's hard link gives its file
    a second directory entry. The index keeps them by entry (the folded name and the
    directory it is in), so a lookup costs the same however many links there are, and
    a claim leaves the index when it is retired.
    """

    by_key: dict[str, Claim] = field(default_factory=dict)
    # The key each claimed path was claimed under, by spelling, so a release finds the
    # claim after a symlink in its path was replaced and the path resolves elsewhere.
    _key_of: dict[str, str] = field(default_factory=dict)
    # (st_dev, st_ino) -> entry (folded name, parent st_dev, parent st_ino) -> claim.
    # Names that fold to one entry key can still be distinct entries (``A`` beside
    # ``a`` on a case-sensitive filesystem), so each entry key holds its claims by
    # exact spelling.
    _by_id: dict[_FileId, dict[_FoldedEntryKey, dict[str, Claim]]] = field(
        default_factory=dict
    )
    # Where each indexed claim sits in ``_by_id``, by ``id``, so retiring it is cheap.
    _slot: dict[int, tuple[_FileId, _FoldedEntryKey, str]] = field(default_factory=dict)
    _unindexed: list[Claim] = field(default_factory=list)
    # Claims that died without a new claim taking their results over: their own
    # result and their tenants' may still report EXTRACTED for an entry that nothing
    # records any more. The caller takes them (``take_orphans``) and settles each,
    # with one look at its entry, against what is on disk.
    orphans: list[Claim] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.by_key)

    def at_key(self, key: str) -> Claim | None:
        """The live claim under ``key``, or ``None``."""
        return self.by_key.get(key)

    def at_path(self, path: Path, key: str) -> Claim | None:
        """The live claim made for exactly ``path``, or ``None``. ``key`` is the key
        ``path`` was claimed under (``claimed_key``), or its current one."""
        claim = self.by_key.get(key)
        if claim is None or not _same_spelling(claim.path, path):
            return None
        return claim

    def claimed_key(self, path: Path) -> str | None:
        """The key ``path`` was claimed under, if it was."""
        return self._key_of.get(os.fspath(path))

    def is_live(self, claim: Claim) -> bool:
        return self.by_key.get(claim.key) is claim

    def claim(
        self,
        path: Path,
        key: str,
        physical: Path,
        index: int,
        tenants: Tenants | None = None,
        *,
        carried: Claim | None = None,
    ) -> Claim:
        """Claim ``path`` under ``key`` for result ``index``. Claiming a key someone
        else holds transfers it: a third member colliding revises the second. The
        superseded claim becomes an orphan unless it is ``carried``, whose tenants
        the caller passed on in ``tenants``."""
        claim = Claim(
            path, index, physical, key, tenants if tenants is not None else Tenants()
        )
        superseded = self.by_key.get(key)
        if superseded is not None:
            self._unindex(superseded)
            if superseded is not carried:
                self.orphans.append(superseded)
        self.by_key[key] = claim
        self._key_of[os.fspath(path)] = key
        self._unindexed.append(claim)
        return claim

    def land(
        self,
        path: Path,
        key: str,
        physical: Path,
        index: int,
        *,
        replaced: Claim | None,
    ) -> Claim:
        """Record that result ``index`` landed a file at ``path``, over the file of
        ``replaced`` (its owner before the write, from :meth:`owner`), if any.

        The replaced claim is retired, even when it was made under another key (a
        case variant under TRUSTED, whose key does not fold it), so it can never
        answer for the new file; its result, which stays EXTRACTED, joins the new
        claim's ``tenants``. A replaced claim under ``key`` itself is superseded by
        the new claim, which keeps its tenants and takes its result as one more."""
        if replaced is None or not self.is_live(replaced):
            # A dead claim's results were made orphans when it died.
            return self.claim(path, key, physical, index)
        tenants = replaced.tenants
        # Its result joins the tenants under either key: under TRUSTED a landing on
        # the same key (``/a`` re-rooted, then ``a``) revises nothing, so the result
        # stays EXTRACTED; one a collision already revised is skipped when settled.
        tenants.add(replaced.result_index)
        if replaced.key != key:
            self._drop(replaced)
        return self.claim(path, key, physical, index, tenants, carried=replaced)

    def take_orphans(self) -> list[Claim]:
        """The orphans (``orphans``) gathered so far, which are cleared."""
        orphans, self.orphans = self.orphans, []
        return orphans

    def retire(self, claim: Claim) -> bool:
        """Drop ``claim`` once its file is gone (replaced, or removed by a write that
        then failed), under whatever key it was made. Whether it was live. It becomes
        an orphan (``orphans``)."""
        if not self._drop(claim):
            return False
        self.orphans.append(claim)
        return True

    def _drop(self, claim: Claim) -> bool:
        if not self.is_live(claim):
            return False
        del self.by_key[claim.key]
        self._unindex(claim)
        return True

    def _unindex(self, claim: Claim) -> None:
        slot = self._slot.pop(id(claim), None)
        if slot is None:
            return
        file_id, entry, spelling = slot
        entries = self._by_id[file_id]
        spellings = entries[entry]
        del spellings[spelling]
        if not spellings:
            del entries[entry]
        if not entries:
            del self._by_id[file_id]

    def release(self, path: Path, key: str) -> bool:
        """Drop the claim made for ``path``, under ``key`` (as for :meth:`at_path`),
        once its content is gone. Whether there was one."""
        claim = self.at_path(path, key)
        return claim is not None and self.retire(claim)

    def owner(self, path: Path, key: str, *, occupied: bool) -> Claim | None:
        """The live claim on the entry at ``path`` now, or else the one under ``key``.

        ``occupied`` says whether ``path`` holds an entry; pass ``False`` where only
        the key's answer is needed, which costs no ``lstat``. When it does, the claim
        under ``key`` stands if the entry is its file. Otherwise the filesystem
        decides: the claim whose file is that entry wins, under whatever name it was
        claimed (a case variant on a case-insensitive filesystem, an 8.3 short name, a
        spelling NTFS's upcase table folds and ``casefold`` does not). With no such
        claim, or none that names this entry rather than another hard link of its
        file, or on a filesystem that reports inode 0, the key decides."""
        if not self.by_key:
            return None
        keyed = self.by_key.get(key)
        if not occupied:
            return keyed
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return keyed
        if st.st_ino == 0:
            return keyed
        if keyed is not None and _is_file_of(keyed, st):
            return keyed
        found = self._entry_owner(path, st)
        return found if found is not None else keyed

    def by_identity(self, path: Path) -> Claim | None:
        """A live claim whose file is the entry at ``path``, under whatever name it
        was claimed, or ``None``: the one naming this entry when the file has several
        hard links and one can be told. ``path`` should hold an entry: this costs an
        ``lstat``, plus one per claim made since the last identity lookup."""
        try:
            st = os.lstat(long_path(path))
        except OSError:
            return None
        if st.st_ino == 0:
            return None
        found = self._entry_owner(path, st)
        if found is not None:
            return found
        for spellings in self._by_id.get((st.st_dev, st.st_ino), {}).values():
            for claim in spellings.values():
                if self.is_live(claim) and _is_file_of(claim, st):
                    return claim
        return None

    def _entry_owner(self, path: Path, st: os.stat_result) -> Claim | None:
        """The live claim on the directory entry at ``path``, which ``st`` describes:
        the claim of its file made in the same directory under a name that folds to
        this one (case, Unicode normalization, a trailing dot or space), the one
        spelled exactly so where several are; for an 8.3 short name on Windows, the
        claim under the long name it expands to; or else the file's only claim when
        the file has one directory entry. A file with several entries and no such
        name has no answer here: its file cannot tell which entry the name reaches,
        and a wrong answer would send a write to another one."""
        if st.st_ino == 0:
            return None
        self._index_new_claims()
        file_id = (st.st_dev, st.st_ino)
        entries = self._by_id.get(file_id)
        if not entries:
            return None
        parent = _dir_id(path)
        if parent is not None:
            claim = self._claim_named(entries, path.name, parent, st)
            if claim is not None:
                return claim
            # An 8.3 short name folds to none of the claimed names. Windows expands
            # it to the long name of the entry it reaches; that name's claim answers.
            # This costs a call only for a file with several entries.
            if _entry_count(st) > 1 or len(entries) > 1:
                long = _long_name(path)
                if long is not None and long != path.name:
                    claim = self._claim_named(entries, long, parent, st)
                    if claim is not None:
                        return claim
        # The file's only claim: one folded entry key, spelled one way, on a file with
        # one directory entry. A file with more (such as a hard-link member whose
        # claim was taken back, its entry still on disk) cannot tell which entry the
        # name reaches, and the claim of another entry would take the write.
        if len(entries) == 1 and _entry_count(st) == 1:
            (spellings,) = entries.values()
            if len(spellings) == 1:
                (claim,) = spellings.values()
                if self.is_live(claim) and _is_file_of(claim, st):
                    return claim
        return None

    def _claim_named(
        self,
        entries: dict[_FoldedEntryKey, dict[str, Claim]],
        name: str,
        parent: tuple[int, int],
        st: os.stat_result,
    ) -> Claim | None:
        """The live claim of the file ``st`` describes made in the directory
        ``parent`` under a name that folds to ``name``: the one spelled ``name``
        where several are."""
        spellings = entries.get((_folded(name), *parent))
        if not spellings:
            return None
        claim = spellings.get(name)
        if claim is None and len(spellings) == 1:
            (claim,) = spellings.values()
        if claim is not None and self.is_live(claim) and _is_file_of(claim, st):
            return claim
        return None

    def _index_new_claims(self) -> None:
        for claim in self._unindexed:
            if not self.is_live(claim):
                continue
            parent = _dir_id(claim.path)
            if parent is None:
                continue
            try:
                cst = os.lstat(long_path(claim.path))
            except OSError:
                continue
            file_id = (cst.st_dev, cst.st_ino)
            entry = (_folded(claim.path.name), *parent)
            spellings = self._by_id.setdefault(file_id, {}).setdefault(entry, {})
            earlier = spellings.get(claim.path.name)
            if earlier is not None:
                self._unindex(earlier)
                spellings = self._by_id.setdefault(file_id, {}).setdefault(entry, {})
            spellings[claim.path.name] = claim
            self._slot[id(claim)] = (file_id, entry, claim.path.name)
        self._unindexed.clear()


def _folded(name: str) -> str:
    return collision_key(name, ExtractionPolicy.STANDARD)


def _dir_id(path: Path) -> tuple[int, int] | None:
    """The identity of the directory ``path`` is in, following symlinks."""
    try:
        st = os.stat(long_path(path.parent))
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _long_name(path: Path) -> str | None:
    """The last component of ``path`` as Windows expands it (``GetLongPathNameW``):
    the long name an 8.3 short name stands for, or the name itself when it is already
    long. ``None`` off Windows, which has no short names, or when the call fails."""
    # Checked here, not only through ``os.name``, so a type checker on another system
    # skips the Windows-only names below.
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    # pyrefly: ignore[missing-attribute]  # Windows-only; pyrefly ignores the guard
    get_long = ctypes.WinDLL("kernel32", use_last_error=True).GetLongPathNameW
    get_long.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    get_long.restype = wintypes.DWORD
    target = os.fspath(long_path(path))
    size = 512
    while True:
        buf = ctypes.create_unicode_buffer(size)
        needed = get_long(target, buf, size)
        if needed == 0:
            return None
        if needed < size:
            return ntpath.basename(buf.value)
        size = needed


def _entry_count(st: os.stat_result) -> int:
    """How many directory entries the file ``st`` describes has (its link count).

    A function of its own so the tests, which stand a hard link in for a short name or
    a case variant, can leave that link out of the count."""
    return st.st_nlink


def _is_file_of(claim: Claim, st: os.stat_result) -> bool:
    """Whether the entry ``st`` describes is the file at ``claim.path`` now."""
    try:
        return os.path.samestat(st, os.lstat(long_path(claim.path)))
    except OSError:
        return False
