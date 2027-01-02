"""What the RAR5 and the RAR 1.5-4 header walks both keep about one volume: the damage
met on the way, and where salvage's searches stand.

The walks read different headers and confirm a found one differently, so each has its
own loop (``_Rar5Walk``, ``_Rar3Walk``). The rules here are the same for both.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from archivey.exceptions import CorruptionError, EncryptionError
from archivey.internal.backends.rar.headers import (
    _PRIVATE_WALK_ERRORS,
    DamagedServiceHeader,
    RarArchive,
    RarFound,
    RarMemberInfo,
    TrailingData,
    _add_damage,
    _append_damaged_service_header,
    _crc_damaged_service_header,
    _damaged_header,
    _lost_start_text,
    _MemberList,
    _public_walk_error,
    _Rar3Comment,
    _RarSalvage,
    _salvaged_damage,
    _solid_damage_after,
)
from archivey.internal.backends.rar.unar import walk_solid_start


@dataclass(slots=True)
class WalkState:
    """One volume's walk so far. Each walk holds one and updates it as it reads."""

    # Salvage mode (``ArchiveyConfig(salvage=...)``), or ``None``.
    salvage: _RarSalvage | None
    members: _MemberList = field(default_factory=_MemberList)
    headers_encrypted: bool = False
    is_solid: bool = False
    is_volume: bool = False
    needs_next_volume: bool = False

    # --- The main header ---
    main_seen: bool = False
    main_lost: bool = False
    # The signature was lost too (``lose_start``).
    start_lost: bool = False
    # Set when a lost start's search found this volume's own MAIN first: its
    # comment, before any member, is this archive's (``own_comment``). Only a
    # lost start (``lose_start``): after a damaged MAIN (``lose_damaged_main``)
    # a MAIN found later is some other archive's, so its comment is not read.
    main_found_first: bool = False

    # --- Damage ---
    truncated: str | None = None
    damaged: str | None = None
    # ``RarMemberInfo.after_damaged_header`` for the next member of a solid stream.
    solid_damage: Literal["member", "service", "unconfirmed"] | None = None
    # The service headers that are damaged and that the walk went past.
    damaged_service_headers: list[DamagedServiceHeader] = field(default_factory=list)
    damaged_service_headers_omitted: int = 0
    end_block_damaged_at: int | None = None
    trailing_at: TrailingData | None = None

    # --- Salvage's searches ---
    # Set once the walk stopped on damage: every member after is one only salvage
    # lists.
    past_damage: bool = False
    # Where the last search found a header, until the walk has read it, and whether
    # the header being read is that one.
    found_at: int | None = None
    found_here: bool = False
    # The lost bytes the next listed member comes after (``after_lost``).
    pending_lost: str | None = None
    # A search to start before the first header is read (a lost start).
    pending_search: int | None = None
    # ``RarArchive`` fields of the same names, or with ``salvage_`` in front.
    open_error: CorruptionError | None = None
    ended_in_damage: bool = False
    default_stop: Literal["truncated", "damaged"] | None = None
    default_needs_next: bool | None = None

    @property
    def can_salvage(self) -> bool:
        return self.salvage is not None and not self.headers_encrypted

    @property
    def search_spent(self) -> bool:
        """Whether ``SalvageLimits.max_search_bytes`` stopped the searches."""
        return self.salvage is not None and self.salvage.limit_reached

    # --- The main header ------------------------------------------------------------

    @property
    def main_passed(self) -> bool:
        """Whether the walk is past ``MAIN``: it read it, or salvage lost it."""
        return self.main_seen or self.main_lost

    @property
    def own_main_passed(self) -> bool:
        """Whether the volume's own ``MAIN`` is behind the walk: read, or damaged in
        its place after an intact signature. A ``MAIN`` found after it is a nested
        archive's, whose flags are not read."""
        return self.main_seen or (self.main_lost and not self.start_lost)

    @property
    def own_comment(self) -> bool:
        """Whether a comment service here is this archive's: before any damage, or
        after a MAIN a lost start found first and before any member."""
        return not self.past_damage or (self.main_found_first and not self.members)

    @property
    def may_be_solid(self) -> bool:
        """Whether a solid stream may run through the walk's members: the main
        header says so, or it was lost, so nothing says yet (the archive's flag is
        settled from the members after the walk, ``_flags_without_main``, which
        clears what was marked when it is not solid)."""
        return self.is_solid or self.main_lost

    def main_read(self) -> None:
        """``MAIN`` was read: its flags stand, also when a search found it."""
        self.main_seen = True
        self.main_found_first = self.main_lost and self.start_lost
        self.main_lost = False
        if self.main_found_first and not self.members:
            # Only the signature before this MAIN was lost, no member's bytes.
            self.pending_lost = None

    def lose_start(self, start: int, first: int | None) -> None:
        """The signature or the main header of the volume is lost, in salvage mode:
        the walk starts at ``first``, the first header a search from ``start`` found,
        or with a search from ``start`` when that is ``None``."""
        self.main_lost = True
        self.start_lost = True
        self.past_damage = True
        assert self.salvage is not None
        if first is None:
            self.pending_search = start
            return
        # The stream before the first header found is lost even when that header
        # is at ``start``: the source holds none of it. A MAIN found first clears
        # this (``main_read``): then only the signature was lost.
        self.pending_lost = _lost_start_text(self.salvage, start, first)

    def lose_damaged_main(self, exc: CorruptionError) -> None:
        """Salvage mode, the main header failed: the walk reads on without it, and the
        pass ends in the error the default raised."""
        self.open_error = (
            _public_walk_error(exc) if isinstance(exc, _PRIVATE_WALK_ERRORS) else exc
        )
        self.main_lost = True

    # --- Damage ---------------------------------------------------------------------

    def set_truncated(self, text: str | None) -> None:
        """Record a cut; the first one is kept, as the error the default ends in."""
        if self.truncated is None:
            self.truncated = text

    def add_damage(self, text: str) -> None:
        self.damaged = _add_damage(self.damaged, text)

    def add_stop(self, exc: CorruptionError, start: int) -> None:
        """Record the damaged header at ``start``, where the walk stops, or from where
        salvage searches on."""
        text = _salvaged_damage if self.can_salvage else _damaged_header
        self.add_damage(text(exc, start))

    def add_service_damage(self, source: RarMemberInfo | DamagedServiceHeader) -> None:
        if not _append_damaged_service_header(self.damaged_service_headers, source):
            self.damaged_service_headers_omitted += 1

    def found_block_failed(self, exc: CorruptionError, start: int) -> int:
        """Past damage in salvage mode, the header at ``start`` passed its check and
        then failed: a field it declares, a record it holds, or its place among the
        others (a split, a seek past its data) is invalid. That is damage the search
        found, not the end of the open: the damage is recorded after the default's,
        and the return value is where the search goes on: the byte after the header's
        first. Raises ``exc`` before the damage, or with no search to make."""
        if (
            not self.past_damage
            or not self.can_salvage
            or isinstance(exc, EncryptionError)
        ):
            raise exc
        self.add_stop(exc, start)
        self.found_here = False
        members = self.members
        if members and members[-1].header_offset == start:
            # Listed before the failure (a seek past its data): as the damaged
            # header where a walk stops, it is not listed.
            members.pop()
        return start + 1

    # --- FILE and service headers -----------------------------------------------------

    def enter_header(
        self,
        member: RarMemberInfo,
        *,
        is_file: bool,
        data_size: int,
        damaged_at: tuple[int, int] | None,
    ) -> bool:
        """Mark ``member`` with the damage before it in its solid stream, and return
        whether it restarts the decoder.

        ``damaged_at``: its volume and offset, when its CRC failed and the headers
        after it confirmed its sizes. A service header is then reported as damaged:
        the walk reads nothing in it, as ``unrar`` skips it.
        """
        damaged = damaged_at is not None
        starts = restarts = False
        if is_file:
            starts, restarts = walk_solid_start(member, damaged=damaged)
        if restarts:
            self.solid_damage = None
        member.after_damaged_header = None if starts else self.solid_damage
        if damaged_at is not None:
            member.damaged_header = damaged_at
            if self.may_be_solid:
                self.solid_damage = _solid_damage_after(
                    self.solid_damage, not is_file, data_size
                )
            if not is_file:
                self.add_service_damage(
                    _crc_damaged_service_header(member.filename, damaged_at[1])
                )
        return restarts

    def mark_found(
        self,
        member: RarMemberInfo,
        offset: int,
        *,
        check: Literal["followed", "after_data", "crc32"],
        restarts: bool,
    ) -> None:
        """Flag a confirmed member only salvage lists, and what was lost before it."""
        member.found = RarFound(
            "header_search",
            offset,
            confirmed=True,
            searched=self.found_here,
            check=check,
        )
        member.after_lost, self.pending_lost = self.pending_lost, None
        # The first member after a search's lost bytes, wherever the search landed (on
        # it, or on a service header before it), unless it restarts the decoder.
        if self.may_be_solid and member.after_lost is not None and not restarts:
            self.solid_damage = _solid_damage_after(self.solid_damage, False, 0)

    # --- Searches -------------------------------------------------------------------

    def begin_search(self, lost: str) -> None:
        """A search goes past damage; ``lost`` says what the next member comes after,
        unless something lost before it is still to be reported.

        At the first search of the volume, where the default stops, this records the
        error the default ends in there and whether it reads the next volume."""
        if self.default_needs_next is None:
            self.default_needs_next = self.needs_next_volume
            if self.truncated is not None:
                self.default_stop = "truncated"
            elif self.damaged is not None:
                self.default_stop = "damaged"
        self.past_damage = True
        if self.pending_lost is None:
            self.pending_lost = lost

    def search_ended(self, found: int | None) -> None:
        """The walk goes on at ``found``, or the search ran to the volume's end."""
        self.ended_in_damage = found is None
        if found is not None:
            self.found_at = found

    def reached(self, offset: int) -> None:
        """The walk read the header at ``offset``."""
        self.found_here = self.found_at == offset
        self.found_at = None

    # --- The result -----------------------------------------------------------------

    def archive(
        self,
        *,
        version: int,
        comment: str | _Rar3Comment | None,
        sfx_offset: int,
        volume_index: int,
    ) -> RarArchive:
        """The volume as walked, without the fields only one of the two formats has."""
        return RarArchive(
            version=version,
            is_solid=self.is_solid,
            has_header_encryption=self.headers_encrypted,
            comment=comment,
            members=self.members,
            sfx_offset=sfx_offset,
            is_volume=self.is_volume,
            needs_next_volume=self.needs_next_volume,
            damaged_service_headers=self.damaged_service_headers,
            damaged_service_headers_omitted=self.damaged_service_headers_omitted,
            truncated=self.truncated,
            damaged=self.damaged,
            end_block_damaged_volumes=(
                {volume_index: self.end_block_damaged_at}
                if self.end_block_damaged_at is not None
                else {}
            ),
            trailing_data_volumes=(
                {volume_index: self.trailing_at} if self.trailing_at is not None else {}
            ),
            open_error=self.open_error,
            main_lost=self.main_lost,
            salvage_ended_in_damage=self.ended_in_damage,
            salvage_lost_at_end=self.pending_lost is not None,
            default_stop=self.default_stop,
            default_needs_next=self.default_needs_next,
        )
