"""How far one member stream's reads have verified its data (``StreamLevel``).

``ArchiveStreamImpl`` holds one :class:`StreamLevel`. It keeps the flags that decide
the stream's own proofs (whether its reads ran from the start without a seek, and
whether one reached the end), the codec's per-frame watch, and the sync that raises
the reader's member to what the stream has proved (``raise_member_level``). The
stream tells it what each read and seek did; the layers below answer through
:func:`~archivey.internal.streams.verification.ask_verification_proofs`, and the
member verifier through its own ``proofs()``.

A plain object, not an ``io`` layer: the stream asks it a field or two on each read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from archivey.internal.streams.verification import (
    NO_PROOFS,
    VerificationProofs,
    ask_verification_proofs,
    find_frame_watch,
    note_frame_unchecked,
    proofs_of,
    raise_member_level,
)
from archivey.types import Verification

if TYPE_CHECKING:
    from typing import BinaryIO

    from archivey.internal.streams.checked_spans import LevelRefresh
    from archivey.internal.streams.verify import MemberVerifier
    from archivey.types import ArchiveMember


class StreamLevel:
    """One stream's verification state, and the sync of its member's level."""

    __slots__ = (
        "checks_content",
        "ended_from_start",
        "frame_watch",
        "frames_pending",
        "member",
        "refresh",
        "sync_due",
        "synced_final",
        "uninterrupted",
    )

    def __init__(self, checks_content: bool) -> None:
        # The decoder checks every byte against a checksum of its own when it decodes
        # from the start to the end (a gzip, bzip2, lzip or zlib codec stream). A
        # ``bool``: a plugin's ``checked`` may be any truthy value, and the shared
        # proof records (``proofs_of``) are keyed by ``bool``s.
        self.checks_content = checks_content
        # The stream is in one run from position 0: no seek since it opened, or since
        # the last seek to 0, may have skipped bytes (``note_seek``). A codec's own
        # checksum (``checks_content``) counts only for a read to the end in such a
        # run: a seek through an index skips bytes the decoder never saw. The run
        # assumes the inner starts at 0.
        self.uninterrupted = True
        # A read reached the end during an uninterrupted run (``note_end``). Like the
        # verifier's flags it survives a rewind.
        self.ended_from_start = False
        # The reader's own member the stream reads, set by ``open()`` and
        # ``stream_members()``: ``verified`` and ``verifiable`` mirror it, and what
        # the stream proves raises it (``sync``). ``None`` for a stream of no listed
        # member (``open_stream()``), which keeps its own level.
        self.member: ArchiveMember | None = None
        # The reader's refresh of its members' levels from the checks of the codec
        # under them (``checked_spans``), run before each sync.
        self.refresh: LevelRefresh | None = None
        # Set by ``sync`` while a frame read later may still lower the member's
        # ``verifiable`` (``frame_verdict``): each read and seek then asks for one
        # (``sync_frame_unchecked``), so the member's ceiling falls with the
        # stream's.
        self.frames_pending = False
        # The codec layer's frame check ``sync_frame_unchecked`` asks, found once.
        self.frame_watch: Callable[[], bool] | None = None
        # True once ``sync`` ran after an uninterrupted read to EOF with no password
        # doubt, so a close can skip a redundant sync when ``refresh`` is ``None``
        # (``ArchiveStreamImpl._close``).
        self.synced_final = False
        # Set by a lazy open inside a read: the member is told what the open proved
        # when that read returns, or when its inner read raises. Until then the member
        # shows its level from before the open. ``sync`` clears it.
        self.sync_due = False

    def note_seek(self, position: int | None) -> None:
        """A seek left the stream at ``position`` (``None``: unknown, after a seek
        that raised). Any seek but one to 0 ends the run from the start, even a
        ``SEEK_END`` that did not move: the inner may have taken it as a shortcut past
        bytes or a trailer its decoder never read."""
        self.uninterrupted = position == 0

    def note_end(self) -> None:
        """A read reached the end: every length and end-of-data check below the
        stream ran on all of it, if the read was in the run from the start."""
        if self.uninterrupted:
            self.ended_from_start = True

    def proofs_over(
        self,
        below: VerificationProofs,
        verifier: MemberVerifier | None,
        *,
        frames: bool = True,
    ) -> VerificationProofs:
        """The stream's proofs on top of ``below``, the layers' answer under it.

        The stream's own proofs, the verifier's and ``below`` are joined in one record
        (the same as ``combine`` twice): this runs on every member-level sync.
        ``frames=False`` leaves out a codec's per-frame checks (``frame_verdict``).
        """
        ended = self.ended_from_start
        frames_content, frames_possible = (
            self.frame_verdict(below) if frames else (False, False)
        )
        v = verifier.proofs() if verifier is not None else NO_PROOFS
        checks_content = self.checks_content
        return proofs_of(
            v.key_in_doubt or below.key_in_doubt,
            ended or v.ended or below.ended,
            (checks_content and ended) or frames_content or v.content or below.content,
            checks_content
            or frames_possible
            or v.content_possible
            or below.content_possible,
            v.per_frame or below.per_frame,
            v.frames_checked or below.frames_checked,
            v.frame_unchecked or below.frame_unchecked,
        )

    def frame_verdict(self, below: VerificationProofs) -> tuple[bool, bool]:
        """What a codec whose check is optional per frame (``per_frame``) proves: whether
        its checks covered every byte, and whether a read can still make them do so.

        They cover every byte once a read from the start has ended with every frame
        checked (``frames_checked``); a read that jumped past frames proves nothing
        about them. A read from the start can still reach that until a frame without a
        check is found, by this stream or an earlier stream of the member
        (``ArchiveMember._frame_unchecked``), or such a read ends with no checked
        frame. Until a frame's header is read its check is unknown, and ``verifiable``
        is the most a read can reach, so it counts as checked.
        """
        if not below.per_frame:
            return False, False
        member = self.member
        unchecked = below.frame_unchecked or (
            member is not None and member._frame_unchecked
        )
        if unchecked:
            return False, False
        if self.ended_from_start:
            return below.frames_checked, below.frames_checked
        return False, True

    def sync(self, inner: BinaryIO | None, verifier: MemberVerifier | None) -> None:
        """Raise the member to what the stream has proved (``raise_member_level``).

        Before the stream opens its data (``inner`` is ``None``) it proves nothing,
        and its ceiling is still the listing's, so only an opened stream settles the
        member's ``verifiable``. A frame found without a check lowers it
        (``note_frame_unchecked``).
        """
        member = self.member
        if member is None:
            return
        self.sync_due = False
        if self.refresh is not None:
            self.refresh()
        if inner is None:
            return
        # The layers are asked once: a sync runs on every open, end of data and close,
        # and each answer walks the whole stack.
        below = ask_verification_proofs(inner)
        without: Verification | None = None
        if below.per_frame:
            possible = self.frame_verdict(below)[1]
            without = ceiling_of(self.proofs_over(below, verifier, frames=False))
            if not possible:
                note_frame_unchecked(member, without)
            # A frame read later can lower the ceiling only while the frames' checks
            # are all that may make it CHECKSUM (a stored CRC makes it so anyway).
            self.frames_pending = (
                possible
                and not self.ended_from_start
                and without is not Verification.CHECKSUM
            )
            if self.frames_pending and self.frame_watch is None:
                self.frame_watch = find_frame_watch(inner)
        # After ``note_frame_unchecked``: the frames' verdict reads the member's flag.
        proofs = self.proofs_over(below, verifier)
        raise_member_level(
            member, level_of(proofs), ceiling_of(proofs), without_frames=without
        )
        # ``ended_from_start`` already implies ``not self.frames_pending`` above, so
        # only a password key still in doubt can allow a later close-time sync to
        # raise this stream's own contribution any further.
        if self.ended_from_start and not proofs.key_in_doubt:
            self.synced_final = True

    def sync_frame_unchecked(
        self, inner: BinaryIO | None, verifier: MemberVerifier | None
    ) -> None:
        """Tell the member when a read or seek found a frame with no check.

        That is the only change a read short of the end can make to the member's
        ceiling (``frames_pending``), so such a read asks only the codec layer
        (``find_frame_watch``), not the whole stack as a full sync does.
        """
        watch = self.frame_watch
        if watch is not None and watch():
            self.sync(inner, verifier)


def level_of(proofs: VerificationProofs) -> Verification:
    """The level ``proofs`` add up to, for a stream that has opened its data."""
    # A checksum that matched every byte proves the key as well: a wrong key does not
    # decrypt to data that matches it.
    if proofs.ended and proofs.content:
        return Verification.CHECKSUM
    if proofs.key_in_doubt:
        return Verification.NONE
    if proofs.ended:
        return Verification.LENGTH
    return Verification.UNLOCKED


def ceiling_of(proofs: VerificationProofs) -> Verification:
    """The most a read to the end can prove, given ``proofs``."""
    if proofs.content_possible:
        return Verification.CHECKSUM
    if proofs.key_in_doubt:
        return Verification.NONE
    return Verification.LENGTH
