"""Retained metadata-byte accounting for :class:`~archivey.config.ListingLimits`.

A listing bomb is an archive whose member list, not its data, costs too much memory:
millions of members, or huge names, comments or extra fields. Each reader owns one
:class:`ListingLimitTracker` and charges every member to it as the listing registers
it, so ``max_members`` and ``max_metadata_bytes`` refuse the archive while it is being
listed. Parsers that keep metadata before members exist (7z, RAR, ISO) weigh it with
:func:`text_bytes` and :func:`check_metadata_budget` by the same rules.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from archivey.config import ListingLimits
from archivey.exceptions import ResourceLimitError
from archivey.internal.bomb_tracker import AlwaysStopResourceLimitError
from archivey.internal.callback_scope import own_refusal
from archivey.internal.nesting import UNCAPPED_STEP
from archivey.types import ArchiveMember

if TYPE_CHECKING:
    from archivey.internal.nesting import NestDraws


def str_retained_bytes(value: str) -> int:
    """What archivey counts a kept ``str`` as, toward
    ``ListingLimits.max_metadata_bytes``: its length when it is ASCII, else four bytes
    per character, the most UTF-8 takes for one.

    A reader that keeps text beyond its members (a table of paths it looks names up
    in) passes this to :meth:`~archivey.formats.ReaderContext.charge_metadata`, so the
    text counts as archivey counts a member's name. The bound is cheap on purpose: the
    limit is a safety cap, and encoding every name would cost more than it saves.
    """
    n = len(value)
    return n if value.isascii() else n * 4


def _retained_bytes(value: object) -> int:
    """Retained size of a ``str``/``bytes`` value; anything else weighs nothing."""
    if isinstance(value, str):
        return str_retained_bytes(value)
    if isinstance(value, bytes):
        return len(value)
    return 0


def text_bytes(value: str | bytes | None) -> int:
    """Retained weight of one stored text field, by the rule :class:`ListingLimitTracker`
    uses for member fields: ``bytes`` by length, ``str`` per :func:`str_retained_bytes`.

    For a parser that weighs what it keeps before members are registered (7z, RAR).
    """
    return _retained_bytes(value)


# What one entry of a nested dict keyed by a number retains beyond its value's bytes:
# the key object, the dict slot and the value's object header. Measured 69 bytes for
# a ZIP extra field with one byte of data (CPython 3.11, int key over 256).
NUMBERED_ENTRY_BYTES = 72

# What one entry of a nested dict keyed by text retains beyond its key's and value's
# bytes: the key's ``str`` object and the dict slot. Measured 70 to 93 bytes for
# ``extra["tar.pax_headers"]`` entries with short keywords and empty values (CPython
# 3.11, 100 to 350,000 entries, by how full the dict's table is).
# `dev-docs/topics/limits.md` lists this weight. Without it a PAX entry of a short
# keyword would weigh about 5 bytes against the 90 it keeps, and TAR gives each member
# that has PAX records of its own a copy of the global ones, so a 2 MB archive of one
# large global header and 100 small members would keep 1.5 GB under the default 64 MiB
# cap.
TEXT_ENTRY_BYTES = 96


def _extra_bytes(extra: Mapping[str, object]) -> int:
    """Sum retained ``str``/``bytes`` lengths in ``extra`` (one-level nested dicts).

    Values count at both levels; keys count only inside a nested dict. A top-level
    key is a format-defined literal (``zip.compress_type``, ``tar.type``) that no
    archive sizes, so charging it would only tighten the cap by a per-format toll.
    A nested key is archive text: TAR copies every PAX record into
    ``extra["tar.pax_headers"]``, where the keyword is as attacker-sized as the value.
    A nested key that is not text (a ZIP extra field's tag in
    ``extra["zip.extra_fields"]``) weighs ``NUMBERED_ENTRY_BYTES``: the archive sets
    how many entries there are, and an empty value would otherwise weigh nothing. A
    nested text key weighs ``TEXT_ENTRY_BYTES`` more than its bytes, for the same
    reason: the objects an entry keeps outweigh a short key and value many times.
    """
    total = 0
    for value in extra.values():
        if type(value) is int:
            # The common value (``zip.compress_type``, ``tar.type``): weighs nothing.
            continue
        if isinstance(value, dict):
            for nested_key, nested in value.items():
                key_bytes = (
                    TEXT_ENTRY_BYTES + _retained_bytes(nested_key)
                    if isinstance(nested_key, (str, bytes))
                    else NUMBERED_ENTRY_BYTES
                )
                total += key_bytes + _retained_bytes(nested)
        else:
            total += _retained_bytes(value)
    return total


def member_metadata_bytes(member: ArchiveMember) -> int:
    """Retained metadata weight for one member (listing bomb accounting)."""
    # Hot path for every listing: most optional string fields are None, and the
    # ``str_retained_bytes`` rule is inlined for the name.
    name = member.name
    total = len(name) if name.isascii() else len(name) * 4
    raw_name = member.raw_name
    if raw_name is not None:
        total += len(raw_name)
    comment = member.comment
    if comment is not None:
        total += str_retained_bytes(comment)
    link_target = member.link_target
    if link_target is not None:
        total += str_retained_bytes(link_target)
    uname = member.uname
    if uname is not None:
        total += str_retained_bytes(uname)
    gname = member.gname
    if gname is not None:
        total += str_retained_bytes(gname)
    extra = member.extra
    if extra:
        total += _extra_bytes(extra)
    return total


def archive_comment_bytes(comment: str | None) -> int:
    if comment is None:
        return 0
    return str_retained_bytes(comment)


class ListingLimitTracker:
    """Accumulate member count + retained metadata; optionally raise when caps are crossed.

    ``outer`` is the tracker of the reader this one's reader reads inside
    (``ReaderContext.open_nested``). One nest of archives has one
    ``max_metadata_bytes`` budget (maintainer ruling, 2026-11-08: "charge across the
    nesting"), kept by the outermost tracker. An inner tracker counts its members
    itself only: each of them reaches the outermost listing as a member that tracker
    counts, with the same strings. What an inner level keeps beyond the members it
    hands out (a held member, a walk charge, an archive comment, a link target
    weighed late, a TAR sparse map) is charged to the outermost tracker too, while
    the inner level is open, and its checks count it.

    ``budget`` is what the reader draws its members from on its nest's account
    (:class:`~archivey.internal.nesting.NestDraws`), or ``None`` for a reader
    ``open_nested`` builds: its members reach the outermost listing, which draws them.
    """

    def __init__(
        self,
        limits: ListingLimits,
        *,
        budget: NestDraws | None = None,
        outer: ListingLimitTracker | None = None,
        owner: object | None = None,
    ) -> None:
        self._limits = limits
        # What this tracker's refusals are stamped with: its reader's refusal stamp
        # (``callback_scope.own_refusal``).
        self._owner = owner
        # The shared pool members are also drawn from, and how many this reader has
        # drawn: a listing walked again after ``reset`` draws only past that.
        self._budget = budget
        self._budget_members = 0
        # The outermost tracker of the nest: this one, for a reader not read inside
        # another.
        self._root: ListingLimitTracker = outer._root if outer is not None else self
        # On the outermost tracker: what the open inner levels keep beyond their
        # members (``_charge_outward``). Always 0 on an inner tracker.
        self._nested_bytes = 0
        # On an inner tracker: its share of the outermost tracker's ``_nested_bytes``.
        self._charged_outward = 0
        self.member_count = 0
        self.metadata_bytes = 0
        self._archive_comment_counted = False
        # Members a reader holds back before yielding them (``hold_member``): what
        # each was charged, by identity, until ``release_member`` takes it off.
        self._held: dict[int, tuple[object, int]] = {}
        self._held_bytes = 0
        # What a reader keeps while it walks, beyond its members (``charge_walk``),
        # taken off when the walk ends.
        self._walk_bytes = 0
        # What a reader keeps for its whole life (``keep``): part of
        # ``metadata_bytes``, and still counted after ``reset``.
        self._kept_bytes = 0

    def reset(self) -> None:
        self.member_count = 0
        self.metadata_bytes = self._kept_bytes
        self._archive_comment_counted = False
        self._held = {}
        self._held_bytes = 0
        self._walk_bytes = 0
        self.leave_nest()
        # What the reader still keeps stays on the nest's account.
        self._charge_outward(self._kept_bytes, enforce=False, what="what it keeps")

    def leave_nest(self) -> None:
        """Take off what this inner tracker charged the outermost one: its reader has
        ended its walk, or closed."""
        root = self._root
        if root is not self:
            root._nested_bytes -= self._charged_outward
            self._charged_outward = 0

    def _charge_outward(self, nbytes: int, *, enforce: bool, what: str) -> None:
        """Charge ``nbytes`` this inner tracker keeps to the outermost tracker, and
        raise when the nest's total would cross ``max_metadata_bytes``. ``what``
        names them, for the refusal. Nothing to do on the outermost tracker, whose own
        total is checked with the inner levels' charges."""
        root = self._root
        if root is self:
            return
        total = root.metadata_bytes + root._nested_bytes + nbytes
        max_meta = self._limits.max_metadata_bytes
        if enforce and max_meta is not None and total > max_meta:
            raise metadata_limit_error(
                max_meta,
                f"retained {total} bytes across an archive and the archives inside "
                f"it, {self._charged_outward + nbytes} of them by an inner archive "
                f"for {what}",
                owner=self._owner,
            )
        root._nested_bytes += nbytes
        self._charged_outward += nbytes

    def _uncharge_outward(self, nbytes: int) -> None:
        """Take ``nbytes`` this inner tracker charged off the outermost tracker."""
        root = self._root
        if root is not self:
            root._nested_bytes -= nbytes
            self._charged_outward -= nbytes

    def charge_walk(self, nbytes: int, what: str) -> None:
        """Charge ``nbytes`` a reader keeps while it walks (a name table, a header)
        to ``max_metadata_bytes``, with the members, and refuse them before the
        reader allocates them. ``what`` names them, for the refusal. The charge
        stays until :meth:`release_held`, at the walk's end. An inner tracker
        charges them to the outermost one too (``_charge_outward``)."""
        next_bytes = self.metadata_bytes + nbytes
        max_meta = self._limits.max_metadata_bytes
        if max_meta is not None and next_bytes + self._nested_bytes > max_meta:
            raise metadata_limit_error(
                max_meta,
                f"retained {next_bytes + self._nested_bytes} bytes, {nbytes} of them "
                f"for {what}",
                owner=self._owner,
            )
        self._charge_outward(nbytes, enforce=True, what=what)
        self.metadata_bytes = next_bytes
        self._walk_bytes += nbytes

    def release_walk(self, nbytes: int) -> None:
        """Take off ``nbytes`` of what :meth:`charge_walk` charged, which the walk
        no longer keeps."""
        assert 0 <= nbytes <= self._walk_bytes, (nbytes, self._walk_bytes)
        self.metadata_bytes -= nbytes
        self._walk_bytes -= nbytes
        self._uncharge_outward(nbytes)

    def keep(self, nbytes: int, what: str) -> None:
        """Charge ``nbytes`` a reader keeps for as long as it is open (tables its
        member reads need) to ``max_metadata_bytes``, with the members and what the
        walk keeps, and refuse them before the reader allocates them. ``what`` names
        them, for the refusal. Unlike :meth:`charge_walk`, the charge stays across
        listings (``reset``); an inner tracker's leaves the nest when its reader
        closes (``leave_nest``)."""
        next_bytes = self.metadata_bytes + nbytes
        max_meta = self._limits.max_metadata_bytes
        if max_meta is not None and next_bytes + self._nested_bytes > max_meta:
            raise metadata_limit_error(
                max_meta,
                f"retained {next_bytes + self._nested_bytes} bytes, "
                f"{self._kept_bytes + nbytes} of them kept for {what} and what was "
                "kept before it",
                owner=self._owner,
            )
        self._charge_outward(nbytes, enforce=True, what=what)
        self.metadata_bytes = next_bytes
        self._kept_bytes += nbytes

    def release_kept(self, nbytes: int) -> None:
        """Take off ``nbytes`` of what :meth:`keep` charged, which the reader has
        closed: a stream it keeps no longer."""
        assert 0 <= nbytes <= self._kept_bytes, (nbytes, self._kept_bytes)
        self.metadata_bytes -= nbytes
        self._kept_bytes -= nbytes
        self._uncharge_outward(nbytes)

    def account_archive_comment(self, comment: str | None) -> None:
        """Charge the archive's comment to ``max_metadata_bytes``, once per listing."""
        if self._archive_comment_counted:
            return
        self._archive_comment_counted = True
        added = archive_comment_bytes(comment)
        if added <= 0:
            return
        self._add_bytes(added, enforce=True)

    def account_member(self, member: ArchiveMember) -> None:
        """Count one registered member and its metadata, refusing it past either cap."""
        # Called once per member of every listing, so the checks are inlined; each
        # raise still goes through the shared helpers.
        # An inner tracker does not charge its members outward: the outermost
        # listing counts each of them as it lists it.
        next_count = self.member_count + 1
        next_bytes = self.metadata_bytes + member_metadata_bytes(member)
        limits = self._limits
        max_members = limits.max_members
        if max_members is not None and next_count > max_members:
            self._check_members(next_count)
        max_meta = limits.max_metadata_bytes
        if max_meta is not None and next_bytes + self._nested_bytes > max_meta:
            self._check_metadata(next_bytes)
        if self._budget is not None:
            self._draw_budget_members(next_count)
        # Raises before storing, so a refused member changes neither total.
        self.metadata_bytes = next_bytes
        self.member_count = next_count

    def account_run(self, members: Sequence[ArchiveMember]) -> bool:
        """:meth:`account_member` for all of ``members``, or ``False``, with none
        counted, when one of them may be past a cap: count them one by one then."""
        next_count = self.member_count + len(members)
        next_bytes = self.metadata_bytes + sum(map(member_metadata_bytes, members))
        limits = self._limits
        if limits.max_members is not None and next_count > limits.max_members:
            return False
        if (
            limits.max_metadata_bytes is not None
            and next_bytes + self._nested_bytes > limits.max_metadata_bytes
        ):
            return False
        if self._budget is not None:
            try:
                self._draw_budget_members(next_count)
            except ResourceLimitError:
                return False
        self.metadata_bytes = next_bytes
        self.member_count = next_count
        return True

    def _draw_budget_members(self, next_count: int) -> None:
        """Draw the shared budget up to ``next_count`` members, past what this reader
        has drawn already; the budget refuses, counting none, past its cap."""
        budget = self._budget
        if budget is not None and next_count > self._budget_members:
            budget._draw_members(next_count - self._budget_members)
            self._budget_members = next_count

    def hold_member(self, member: ArchiveMember, reason: str) -> None:
        """Charge a member a reader holds back before yielding it, as one member and
        its metadata.

        ``reason`` says what the held members wait for, for the refusal. The charge
        stays until :meth:`release_member`, called when the member is yielded and
        counted by :meth:`account_member`, so a held member is counted once.
        """
        self.hold(member, member_metadata_bytes(member), reason, name=member.name)

    def hold(self, held_object: object, nbytes: int, reason: str, *, name: str) -> None:
        """:meth:`hold_member` for what a reader holds before it has the member
        (``held_object``, kept by identity): ``nbytes``, at least what
        :func:`member_metadata_bytes` will give for it. ``name`` names it if it is
        held twice. The charge stays until :meth:`release`."""
        key = id(held_object)
        if key in self._held:
            raise ValueError(f"member {name!r} is already held")
        held = len(self._held) + 1
        held_bytes = self._held_bytes + nbytes
        next_count = self.member_count + 1
        next_bytes = self.metadata_bytes + nbytes
        limits = self._limits
        max_members = limits.max_members
        if max_members is not None and next_count > max_members:
            raise own_refusal(
                ResourceLimitError(
                    f"Listing limit reached: max_members={max_members} (counted "
                    f"{next_count} members, {held} of them {reason})"
                ),
                self._owner,
            )
        max_meta = limits.max_metadata_bytes
        if max_meta is not None and next_bytes + self._nested_bytes > max_meta:
            raise metadata_limit_error(
                max_meta,
                f"retained {next_bytes + self._nested_bytes} bytes, {held_bytes} of "
                f"them for {held} {reason}",
                owner=self._owner,
            )
        # The nest's check goes first: a refused charge leaves nothing behind, while a
        # budget draw cannot be taken back. A refused draw takes the charge off.
        self._charge_outward(nbytes, enforce=True, what=f"{held} {reason}")
        # Drawn as account_member draws, before the reader keeps it: the high-water
        # mark means the register after the release does not draw it again.
        try:
            self._draw_budget_members(next_count)
        except BaseException:
            self._uncharge_outward(nbytes)
            raise
        # The object is kept with its charge, so its id is not reused while held.
        self._held[key] = (held_object, nbytes)
        self._held_bytes = held_bytes
        self.member_count = next_count
        self.metadata_bytes = next_bytes

    def release_member(self, member: ArchiveMember) -> None:
        """Take off what :meth:`hold_member` charged for ``member``, if it is held."""
        self.release(member)

    def release(self, held_object: object) -> None:
        """Take off what :meth:`hold` charged for ``held_object``, if it is held."""
        if not self._held:
            return
        entry = self._held.pop(id(held_object), None)
        if entry is not None:
            self._uncharge(entry[1])

    def release_held(self) -> None:
        """Take off every charge still held, and what the walk kept beyond its
        members (:meth:`charge_walk`): the walk that held them has ended."""
        held, self._held = self._held, {}
        for _, nbytes in held.values():
            self._uncharge(nbytes)
        self.metadata_bytes -= self._walk_bytes
        self._uncharge_outward(self._walk_bytes)
        self._walk_bytes = 0

    def _uncharge(self, nbytes: int) -> None:
        self._held_bytes -= nbytes
        self.member_count -= 1
        self.metadata_bytes -= nbytes
        self._uncharge_outward(nbytes)

    def account_link_target(self, target: str, *, enforce: bool = True) -> None:
        """Add a link target that was resolved after its member was registered.

        ZIP, 7z and RAR4 keep a symlink's target in the member's data, which is read
        only once every member is registered, so :meth:`account_member` saw ``None``
        for it. Weighing it here is what makes ``max_metadata_bytes`` hold for
        ``link_target`` too.
        """
        self._add_bytes(str_retained_bytes(target), enforce=enforce)

    def account_retained_bytes(self, nbytes: int) -> None:
        """Add metadata a backend retains for a member outside its public fields.

        TAR keeps a sparse member's map on the ``TarInfo`` it reads the data through,
        where :func:`member_metadata_bytes` cannot see it.
        """
        self._add_bytes(nbytes, enforce=True)

    def _add_bytes(self, nbytes: int, *, enforce: bool) -> None:
        """Add ``nbytes``; ``enforce=False`` records them without refusing, for a
        caller that weighs metadata outside a listing call."""
        next_bytes = self.metadata_bytes + nbytes
        if enforce:
            self._check_metadata(next_bytes)
        self._charge_outward(nbytes, enforce=enforce, what="what it keeps")
        self.metadata_bytes = next_bytes

    def assert_within_limits(self) -> None:
        """Re-check accumulated totals (e.g. when returning a previously built cache)."""
        self._check_members(self.member_count)
        self._check_metadata(self.metadata_bytes)

    def _check_members(self, count: int) -> None:
        max_members = self._limits.max_members
        if max_members is not None and count > max_members:
            raise own_refusal(
                ResourceLimitError(
                    f"Listing limit reached: max_members={max_members} "
                    f"(registered {count} members)"
                ),
                self._owner,
            )

    def _check_metadata(self, nbytes: int) -> None:
        """Check ``nbytes`` of this tracker's own, with what the open inner levels
        keep when this is the outermost tracker."""
        nested = self._nested_bytes
        if nested:
            total = nbytes + nested
            check_metadata_budget(
                self._limits,
                total,
                detail=f"retained {total} bytes, {nested} of them by the archives "
                "inside it",
                owner=self._owner,
            )
        else:
            check_metadata_budget(
                self._limits,
                nbytes,
                detail=f"retained {nbytes} bytes",
                owner=self._owner,
            )


def check_metadata_budget(
    limits: ListingLimits, nbytes: int, *, detail: str, owner: object | None
) -> None:
    """Raise :class:`ResourceLimitError` if ``nbytes`` exceeds ``max_metadata_bytes``.

    ``None`` disables the check. ``detail`` names what was weighed; it goes in the
    parentheses after the limit, so every refusal of this limit reads the same way.
    ``owner`` is the reader's refusal stamp the refusal carries
    (``NestDraws.refusal_stamp``, :func:`metadata_limit_error`).
    """
    check_metadata_bytes(limits.max_metadata_bytes, nbytes, detail=detail, owner=owner)


def check_metadata_bytes(
    max_meta: int | None, nbytes: int, *, detail: str, owner: object | None
) -> None:
    """Same check, for a caller that holds the ``max_metadata_bytes`` value rather
    than a ``ListingLimits``."""
    if max_meta is not None and nbytes > max_meta:
        raise metadata_limit_error(max_meta, detail, owner=owner)


def metadata_limit_error(
    max_meta: int, detail: str, *, owner: object | None
) -> ResourceLimitError:
    """The refusal of ``max_metadata_bytes``, for a caller on a hot path that compares
    itself and builds ``detail`` only once the limit is crossed. It is stamped with
    ``owner``, the refusal stamp of the reader whose budget refused
    (``NestDraws.refusal_stamp``, ``callback_scope.own_refusal``). Every caller
    names it: ``None`` only where no recovery point can see the refusal, outside
    any reader or in a format's own header walk, which no salvage walk runs
    inside (RAR, 7z)."""
    return own_refusal(
        ResourceLimitError(
            f"Listing limit reached: max_metadata_bytes={max_meta} ({detail})"
        ),
        owner,
    )


class ListingDecodeCount:
    """The bytes one listing pass decodes, held to ``ListingLimits.max_decoded_bytes``.

    Counts only while listing work runs on the thread that does it (:meth:`enter` /
    :meth:`leave`, around ``BaseArchiveReader._pull_members_locked`` and
    ``BaseArchiveReader._listing_work``: a walk step, the steps taken at open, the
    listing's link targets), so the bytes a caller reads from a member, between steps
    or on another thread, do not count. :meth:`start_pass` starts the count over for
    each later walk. Draws come through :class:`StageDraws`, from the decode stages
    that also draw a :class:`~archivey.internal.nesting.NestDraws`.

    A reader that ``ReaderContext.open_nested`` builds has the outer reader's count as
    its ``parent``. While the outer listing runs on the same thread, every byte the
    inner reader's decode stages produce is drawn from the outer count, so one outer
    listing pass holds all its levels to one cap (maintainer ruling, 2026-11-08:
    "charge across the nesting"). That holds also when the inner count is not active
    itself: the outer walk drains an inner member's data, which the inner stages
    decode then. The outer walk does not draw that data again
    (``_PluginAdapter._decoded_stream``), so each byte counts once. While its own
    listing work runs, the inner count draws too, against its own copy of the cap.
    An inner walk outside the outer listing, as ``open_member`` reading a payload
    again, counts on the inner count alone.
    """

    __slots__ = (
        "_cap",
        "_drawn",
        "_forwarded",
        "_owner",
        "_parent",
        "_started",
        "entered_by",
    )

    def __init__(
        self,
        cap: int,
        parent: ListingDecodeCount | None = None,
        *,
        owner: object | None = None,
    ) -> None:
        self._cap = cap
        # What its refusals are stamped with: its reader's stamp (``own_refusal``).
        self._owner = owner
        self._drawn = 0
        self._parent = parent
        # Every byte this count has passed to its parent, its own count active or
        # not: this archive's share of the outer listing's total (``_own``).
        self._forwarded = 0
        self._started = False
        # The thread this count is on, if any: what :meth:`leave` puts back.
        self.entered_by: int | None = None

    @property
    def drawn(self) -> int:
        return self._drawn

    def start_pass(self) -> None:
        """A walk starts. The first one keeps what opening the archive decoded (a 7z
        header): that is part of the first listing. A walk started over counts from
        zero."""
        if self._started:
            self._drawn = 0
        self._started = True

    def enter(self) -> None:
        """Count on this thread until :meth:`leave`. The caller reads
        :attr:`entered_by` first, outside the ``try`` that leaves: an interrupt
        between an ``enter`` and the store of what it returned would lose the answer."""
        self.entered_by = threading.get_ident()

    def leave(self, previous: int | None) -> None:
        self.entered_by = previous

    def _active(self) -> bool:
        return self.entered_by is not None and self.entered_by == threading.get_ident()

    def _outer(self) -> ListingDecodeCount | None:
        """The outer listing's count, when it runs on this thread."""
        parent = self._parent
        return parent if parent is not None and parent._active() else None

    def room(self) -> int | None:
        """Bytes left in this pass, or ``None`` when no listing work runs on this
        thread, here or in the outer listing."""
        outer = self._outer()
        outer_room = outer.room() if outer is not None else None
        if not self._active():
            return outer_room
        room = max(0, self._cap - self._drawn)
        return room if outer_room is None else min(room, outer_room)

    def check_left(self, inner: int | None = None) -> None:
        """Raise when this pass is over the cap. ``inner``: what the inner archive on
        whose behalf the outer count is asked has decoded itself (``_error``)."""
        outer = self._outer()
        if outer is not None:
            outer.check_left(self._own(inner))
        if self._active() and self._drawn > self._cap:
            raise self._error(0, inner=inner)

    def draw(self, n: int, inner: int | None = None) -> None:
        if n <= 0:
            return
        active = self._active()
        if active:
            self._drawn += n
        outer = self._outer()
        if outer is not None:
            self._forwarded += n
            outer.draw(n, self._own(inner))
        if active and self._drawn > self._cap:
            raise self._error(0, inner=inner)

    def refuse(self, n: int, what: str, inner: int | None = None) -> None:
        outer = self._outer()
        if outer is not None:
            outer_room = outer.room()
            if outer_room is not None and n > outer_room:
                outer.refuse(n, what, self._own(inner))
        raise self._error(n, what, inner=inner)

    def _own(self, inner: int | None) -> int:
        """What the innermost archive of a call that reaches the outer count has
        passed to it: this count's share (``_forwarded``, which includes what the
        outer walk drained of this archive's members), unless an archive inside this
        one made the call."""
        return self._forwarded if inner is None else inner

    def _error(
        self, n: int, what: str = "", *, inner: int | None = None
    ) -> AlwaysStopResourceLimitError:
        if inner is None:
            detail = f"listing this archive has decoded {self._drawn} bytes"
        else:
            # Raised for an archive inside this one: the total is every level's.
            detail = (
                f"listing an archive and the archives inside it has decoded "
                f"{self._drawn} bytes, {inner} of them by the inner archive being "
                "listed"
            )
        if what:
            detail += f"; {what} would decode {n} more"
        # Archive-wide like the nest's totals: nothing that skips one member's failure
        # (``OnProblem.CONTINUE``, the forward ZIP's drain) may go on decoding past it.
        return own_refusal(
            AlwaysStopResourceLimitError(
                f"Listing limit reached: max_decoded_bytes={self._cap} ({detail})"
            ),
            self._owner,
        )


class StageDraws:
    """A decode stage's draws: the reader's
    :class:`~archivey.internal.nesting.NestDraws` and the listing pass's
    :class:`ListingDecodeCount`, either of which may be absent. Answers the calls
    :class:`~archivey.internal.streams.counting.BudgetDrawStream` and the direct draw
    sites make, as the tighter of the two."""

    __slots__ = ("_budget", "_listing")

    def __init__(self, budget: NestDraws | None, listing: ListingDecodeCount) -> None:
        self._budget = budget
        self._listing = listing

    @staticmethod
    def of(
        budget: NestDraws | None, listing: ListingDecodeCount | None
    ) -> NestDraws | StageDraws | None:
        """What a decode stage draws from: ``None`` for nothing, the budget alone when
        there is no listing cap."""
        if listing is None:
            return budget
        return StageDraws(budget, listing)

    def _bytes_room(self) -> int | None:
        listing = self._listing.room()
        budget = self._budget._bytes_room() if self._budget is not None else None
        if listing is None:
            return budget
        return listing if budget is None else min(listing, budget)

    def _check_bytes_left(self) -> None:
        if self._budget is not None:
            self._budget._check_bytes_left()
        self._listing.check_left()

    def _step(self) -> int:
        # The listing cap alone keeps the wide step: one pass's own reads reach it.
        return UNCAPPED_STEP if self._budget is None else self._budget._step()

    def _read_cap(self, want: int) -> int:
        self._check_bytes_left()
        room = self._bytes_room()
        return want if room is None else min(want, room + 1)

    def _draw_bytes(self, n: int) -> None:
        if self._budget is not None:
            self._budget._draw_bytes(n)
        self._listing.draw(n)

    def _refuse_bytes(self, n: int, what: str) -> None:
        budget = self._budget
        if budget is not None:
            room = budget._bytes_room()
            if room is not None and n > room:
                budget._refuse_bytes(n, what)
        self._listing.refuse(n, what)

    def _draw_whole(self, n: int, what: str) -> None:
        self._check_bytes_left()
        room = self._bytes_room()
        if room is not None and n > room:
            self._refuse_bytes(n, what)
        self._draw_bytes(n)
