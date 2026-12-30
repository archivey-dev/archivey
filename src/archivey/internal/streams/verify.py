"""Decompressed-output digest (and length) verification.

Container digests (``ArchiveMember.hashes``) and optional declared decompressed
length are checked on a clean sequential read to EOF.

Two delivery shapes (same rules, different wrappers):

- :class:`MemberVerifier` — the logic object. **Fused into**
  :class:`~archivey.internal.streams.archive_stream.ArchiveStreamImpl` on the member
  hot path (one fewer Python layer; nested codec ``ArchiveStream``s can collapse).
- :class:`VerifyingStream` — standalone ``BinaryIO`` wrapper around an inner +
  verifier, for checks that must sit below another wrapper: an accelerated codec's
  length backstop, and a ZipCrypto member whose CRC is the only password check.
  Prefer fusion for members.

Per ADR 0014 and ``dev-docs/topics/member-streams.md``:

- Public ``read(n)`` (``n ≥ 1``) is **full-count**: ``n`` bytes or a terminal boundary,
  from one ``inner.read(n)`` — the guarantee is the inner's (fill-or-EOF), and a short
  non-empty return is terminal, never "ask again" (ADR 0014).
- Verification runs on a read that **reaches the end** (declared size, or decoder
  EOS). A partial read is never verified. ``read(0)`` is a no-op (not EOF).
- A seek to position 0 re-arms every check (fresh hashers, no frontier), so a read
  from 0 to the end after any seeks is verified in full. The hashers cover the bytes
  from 0 up to the **hashing frontier** (``_hashed_to``), so a backward seek keeps the
  **checksum**: later reads hash only what lies past the frontier. A forward seek past
  the frontier keeps it too when the inner would decode the skipped bytes anyway (its
  ``nearest_resume_offset`` for the target is at or before the frontier): the next
  read reads those bytes through the hashers first (``MemberVerifier.seek``), so the
  seek itself stays lazy. A seek to or past the declared size keeps it as well:
  concluding hashes the gap. A read that starts past the frontier, after a seek that
  jumped there by an index, an accelerator or random access, **pauses** the checksum:
  the frontier stays where it was, and a seek back to it or behind it followed by a
  read on to the end completes the hash and checks it (the digest verdict is then
  given by that read, after the length verdict was given by the first read to reach
  the end). Length / truncation / over-run stay on and key off bytes **actually
  read** (``_furthest_read_pos``). If a seek jumps to/past the declared size without
  reading the intervening bytes, concluding reads the skipped gap and probes one byte
  past the declared size (``_conclude``) rather than returning ``b""`` blind, so a
  past-EOF ``seek(declared_size)`` still catches truncation (short) *and* over-run
  (long). A member already concluded (``_concluded``) returns with no extra I/O.
- **Size-declared corruption** (digest mismatch / over-run at the declared size):
  the reaching read raises and **withholds** that chunk.
- **Size-unknown corruption**: deliver data bytes; raise on the EOS-observing
  (typically empty) read — no mandatory lookahead withhold.
- **Truncation-shaped**: first read past available returns a short prefix; the
  next empty read raises ``TruncatedError``.
- On ``read(-1)`` / ``readall``, the complete-stream call includes the EOF verdict
  and raises (so ``read(); close()`` cannot silently accept bad content).
- ``close()`` / ``finish_on_close`` MUST NOT introduce a first content
  ``TruncatedError`` / ``CorruptionError`` (teardown errors may still propagate).
- Missing/unknown digest algorithms emit ``DIGEST_UNVERIFIABLE`` and are skipped.
"""

from __future__ import annotations

import hashlib
import io
import zlib
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import TYPE_CHECKING, BinaryIO, NamedTuple, NoReturn, Protocol

from archivey.diagnostics import DiagnosticCode
from archivey.exceptions import (
    ArchiveyError,
    ArchiveyUsageError,
    CorruptionError,
    TruncatedError,
)
from archivey.internal.caller_stop import is_interrupt, lost_bytes_on_interrupt
from archivey.internal.diagnostic_contexts import DigestContext
from archivey.internal.diagnostics_collector import (
    DiagnosticCollector,
    resolve_collector,
)
from archivey.internal.hashing.blake2sp import Blake2sp
from archivey.internal.logs import integrity as logger
from archivey.internal.overrides import override
from archivey.internal.streams.callers_source import from_source_callback
from archivey.internal.streams.decompressor_stream import (
    _LARGE_READ_STEP,
    retire_decoder_children,
)
from archivey.internal.streams.kept_errors import KeptError
from archivey.internal.streams.resume import (
    ask_resume_offset,
    ask_seek_resume_offset,
)
from archivey.internal.streams.streamtools import (
    ReadOnlyIOStream,
    is_closed_file_error,
    is_seekable,
)
from archivey.internal.streams.streamtools.binaryio import decode_to
from archivey.internal.streams.verification import (
    VerificationProofs,
    ask_verification_proofs,
    proofs_of,
)
from archivey.types import HashAlgorithm

if TYPE_CHECKING:
    from archivey.types import ArchiveMember

# Keys are ``HashAlgorithm`` (``member.hashes``). Values are digest ``bytes``
# (CRC-32 as four big-endian bytes). Mapping's key parameter is invariant, so
# this matches every typed caller rather than ``HashAlgorithm | str``.
# Name strings still work at runtime (``_algo_key`` / hashlib lookup) but sit
# outside the typed contract; ``algorithms_available`` is also how a future
# enum member gets a hasher for free.
_ExpectedHashes = Mapping[HashAlgorithm, bytes]
_DigestTransforms = Mapping[HashAlgorithm, Callable[[bytes], bytes]]

# Bounded drain step for sized ``read(-1)``. Must not use ``inner.read(-1)`` on the
# sized branch: ``expected_size`` is a decompression-bomb cap. The step itself is not
# the bound (the drain stops at ``expected_size`` whatever the step), so it is sized
# for speed: a member up to one step arrives as one piece, which ``b"".join`` returns
# without copying. The decoder underneath makes its own calls: up to 1 MiB on a file,
# 64 KiB on a pipe.
_SIZED_DRAIN_CHUNK = _LARGE_READ_STEP


def _algo_key(algorithm: HashAlgorithm | str) -> str:
    """Return the lowercase algorithm name used to choose a hasher.

    A ``HashAlgorithm`` stringifies to its value because it is a ``StrEnum``,
    which ``tests/test_str_enums.py`` pins. A bare string is folded the same
    way, so ``"CRC32"`` and the enum member share one lookup key. A plain
    ``Enum`` base would stringify as ``HashAlgorithm.CRC32``. That name matches
    no hasher, so ``MemberVerifier`` reports ``DIGEST_UNVERIFIABLE`` and does
    not compare the stored digest.
    """
    if type(algorithm) is HashAlgorithm:
        return algorithm.value
    return str(algorithm).lower()


class _IncrementalHasher(Protocol):
    """The subset of the ``hashlib`` hash interface this stage uses."""

    def update(self, data: bytes, /) -> None: ...
    def digest(self) -> bytes: ...


#: Digests whose hasher the caller supplies (a format plugin's SHA-1 or CRC-16): name to
#: (stored value, factory of a fresh hasher). Checked exactly as ``expected`` is.
CustomDigests = Mapping[str, tuple[bytes, Callable[[], _IncrementalHasher]]]


class _Crc32Hasher:
    """A ``hashlib``-shaped wrapper over ``zlib.crc32`` so all algorithms share an interface."""

    __slots__ = ("_value",)
    digest_size = 4

    def __init__(self) -> None:
        self._value = 0

    def update(self, data: bytes, /) -> None:
        self._value = zlib.crc32(data, self._value)

    def digest(self) -> bytes:
        return (self._value & 0xFFFFFFFF).to_bytes(self.digest_size, "big")


def hasher_factory(
    algorithm: HashAlgorithm | str,
) -> Callable[[], _IncrementalHasher] | None:
    """Return a zero-arg factory for an incremental hasher, or ``None`` if unavailable."""
    if type(algorithm) is str and algorithm == "crc32":
        return _Crc32Hasher
    name = _algo_key(algorithm)
    if name == "crc32":
        return _Crc32Hasher
    if name == "blake2sp":
        # RAR5 BLAKE2sp — not in hashlib; zero-dep tree hash on blake2s (see hashing/).
        return Blake2sp
    if name in hashlib.algorithms_available:
        # These digests check integrity, not security: an OpenSSL in FIPS mode
        # refuses MD5 (a .deb's md5sums) and SHA-1 unless the call says so.
        return lambda: hashlib.new(name, usedforsecurity=False)
    return None


class _NotProbed:
    """The type of :data:`_NOT_PROBED`."""


#: No probe past the declared size has returned yet (``MemberVerifier._probed``).
_NOT_PROBED = _NotProbed()


def _probe_past_declared(inner: BinaryIO) -> bytes | None:
    """Read one byte past a member's declared size; ``b""`` means the member ends there,
    and ``None`` that the source was closed first (nothing more, but no end was seen).

    A decoder error propagates: the body goes on past the declared size and does not
    decode, which is damage the read must not hand over as clean. The one error that
    counts as "nothing more" is a closed source. Closing an archive waits for a read in
    its source, not for the whole member read, so ``close()`` can land between the read
    that delivered the last declared byte and this probe. A stored ZIP member's bounded
    view then refuses the probe with the closed-file ``ValueError``, though the probe
    would read no source byte (``test_archive_closed_before_the_overrun_probe``). Every
    declared byte has been delivered, so the over-run verdict is what is given up. On a
    read the digests, checked after this probe, still judge the content, unless a
    read skipped bytes past the hashing frontier and paused them; then a seek back to
    the frontier and a read on to the end is what judges it.
    """
    try:
        return inner.read(1)
    except ValueError as exc:
        if is_closed_file_error(exc):
            return None
        raise


def deferrable_failure(exc: BaseException) -> bool:
    """Whether ``exc`` may wait for the next read at ``PartialDataRecovery.ALL``,
    behind the bytes of the read that met it: a verdict that the member's data is
    damaged (a ``CorruptionError``, or an error raised from one, such as a ZipCrypto
    member's password-or-damage ``EncryptionError``).

    Never a limit or a raised diagnostic, which stop the operation, nor the caller's
    own ``on_source_read`` exception, nor an interrupt: those raise from the read
    that meets them."""
    if not isinstance(exc, Exception) or from_source_callback(exc):
        return False
    return raised_from_corruption(exc)


def raised_from_corruption(exc: BaseException) -> bool:
    """Whether ``exc``, or an error it was raised from (``__cause__``), is a
    ``CorruptionError``: a verdict that the member's data is damaged."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, CorruptionError):
            return True
        seen.add(id(current))
        current = current.__cause__
    return False


class _Owed(NamedTuple):
    """What a call that failed, deferred or held something back leaves for the next
    call. :class:`MemberVerifier` keeps one of these, or ``None`` when nothing is owed.

    Immutable: a call works out the record it leaves and assigns it once, after the
    inner call it made returned, or last in the handler of the error it re-raises
    (``MemberVerifier._leave``). A call that fails before that point leaves the record
    it found.
    """

    held: bytes = b""
    """Bytes a read took through the hashers and then withheld, because an error that
    says nothing about them (the caller's source failing once) stopped it. The caller
    never got them: the next read returns them first. The caller's position is
    ``len(held)`` behind the inner's."""

    held_before_verdict: bool = False
    """The held bytes are the rest of a failed chunk returned under
    ``returns_failed_chunk``: they come before its deferred verdict."""

    deferred: Exception | None = None
    """The error a read deferred under ``returns_failed_chunk``, raised by the next
    read."""

    kept: KeptError | None = None
    """A length or digest verdict this verifier raised. Every later read that asks for
    bytes raises it again, as a fresh copy, until the caller seeks: the member's bytes
    do not change, so neither does the verdict (``_keep_verdict``). After a seek
    (:attr:`rewound`) reads pass through, as on a member stream
    (``dev-docs/topics/member-streams.md``, Guarantees), and the read that reaches the
    end raises it again. A rewind
    to 0 re-arms the checks instead."""

    rewound: bool = False
    """A seek followed the kept verdict."""

    read_through: tuple[int, int] | None = None
    """A forward seek whose skipped bytes the next read hashes first: the seek's target
    (the verifier's position already holds it) and where the inner was left."""

    resume: int | None = None
    """Where the caller was when a conclusion that reads a seek-skipped gap first
    started, kept while that conclusion is owed or its restore seek failed: the retry
    restores the same position, and ``tell()`` reports it."""


_NOTHING_OWED = _Owed()


class MemberVerifier:
    """Incremental digest/length checker over bytes read from an inner stream.

    Not a ``BinaryIO`` itself — :class:`VerifyingStream` and
    :class:`~archivey.internal.streams.archive_stream.ArchiveStreamImpl` own one and
    call :meth:`read` / :meth:`seek` / :meth:`finish_on_close` against their inner
    handle.

    State, in three parts:

    - **Positions** (``_pos``, ``_furthest_read_pos``, ``_hashed_to``) and the hashers.
      The read frontier and the hashing frontier move only over bytes an inner call
      returned, as it returns them; the caller's position moves with a read that
      returns or a seek that lands.
    - **Verdicts** (``_concluded``, ``_digest_checked`` and the proofs): set when the
      verdict is given, after every inner call of the conclusion returned.
    - **What the next call owes** (``_owed``, an immutable :class:`_Owed`): held bytes,
      a deferred or kept verdict, a deferred seek, a conclusion's restore target.
      ``None`` while nothing is owed, so a read tests one field to take the plain
      path. A call replaces the record once it knows the outcome of its inner call,
      so a failed call cannot leave half of a change behind.
    """

    # ``PartialDataRecovery.ALL``: a sized read whose check fails returns its bytes,
    # and the next read raises the check's error (``_defer``). Set by the stream that
    # owns the verifier (``ArchiveStreamImpl.return_failed_chunks``), which reads to
    # the end in sized steps, so a read to the end here still withholds.
    returns_failed_chunk = False
    # What the next call owes the caller; ``None`` while nothing is owed (``_Owed``).
    _owed: _Owed | None = None
    # The caller's position after this seek or ``decode_to`` raised, from the one
    # position query that followed the inner's move (``_note_raised_seek``; ``None``
    # when that query failed), and whether that query ran: a raise from elsewhere in
    # the call leaves it unset. Taken by the stream that owns the verifier
    # (:func:`position_after_raised_seek`), so the inner is not asked twice.
    _raised_seek_at: int | None = None
    _raised_seek_noted = False
    # A call raised and no seek or ``decode_to`` on the inner has returned since. The
    # inner may repeat its error until it is sought, so the next seek is passed on, not
    # deferred.
    _inner_needs_seek = False
    # The hashers take no more bytes, and the digest goes unchecked: a hasher raised
    # (``_hash_span``), or an interrupt stopped a deferred seek's read-through over an
    # inner that cannot say where it stands (``_settle_read_through``).
    _hash_torn = False
    # An interrupt stopped a read over an inner that cannot say where it stands
    # (``_follow_after_interrupt``): every read raises until a seek places the inner.
    _position_lost = False
    # An interrupt stopped a hasher update itself (``_hash_span``): the hashers may
    # hold a part of a piece, so no digest can be given. Every read raises until a
    # seek to 0 starts them again (``_rearm``).
    _hashers_lost = False
    # What the probe past the declared size read (``_conclude_now``), kept for a
    # conclusion that an interrupt stopped before its verdict: the retry judges the
    # same byte, where a second probe would read the one after it. ``_probing`` is
    # set while the probe's read is out and its answer is not stored yet.
    _probed: bytes | None | _NotProbed = _NOT_PROBED
    _probing = False
    # An interrupt stopped the probe's own read (``_unconclude``): whether it took its
    # byte is not known. Every read raises until a seek places the inner.
    _probe_lost = False
    # A read of the inner was asked for and its bytes are not counted yet (``read``).
    _asking = False

    @property
    def deferred(self) -> Exception | None:
        """The error a read deferred under :attr:`returns_failed_chunk`, which the next
        read raises, or ``None``."""
        owed = self._owed
        return None if owed is None else owed.deferred

    def _owing(self) -> _Owed:
        """The record of what is owed, an empty one while nothing is."""
        owed = self._owed
        return _NOTHING_OWED if owed is None else owed

    def _leave(self, owed: _Owed) -> None:
        """Commit ``owed`` as what the next call owes: the one place it changes."""
        self._owed = None if owed == _NOTHING_OWED else owed

    def __init__(
        self,
        expected: _ExpectedHashes,
        *,
        expected_size: int | None = None,
        collector: DiagnosticCollector | None = None,
        member: ArchiveMember | None = None,
        archive_name: str | None = None,
        digest_transforms: _DigestTransforms | None = None,
        end_check: Callable[[int], None] | None = None,
        fill_size: bool = False,
        custom_digests: CustomDigests | None = None,
        bounded: bool = False,
        digest_error: Callable[[CorruptionError], ArchiveyError] | None = None,
    ) -> None:
        self._expected_size = expected_size
        # Builds the error a length or digest verdict raises in place of the plain
        # ``CorruptionError``: under a password nothing confirmed, the
        # wrong-password-or-damage ``EncryptionError`` (a plugin's ``INCONCLUSIVE``, a
        # RAR 1.5-4 member).
        self._digest_error = digest_error
        # The inner stream never returns a byte past ``expected_size`` (a plugin's
        # ``MemberData.bounded``), so the over-run probe is skipped. A short stream
        # still raises TruncatedError.
        self._bounded = bounded
        # With no declared size: called with the member's length before the digest
        # verdict, to refuse a length the archive rules out (it raises).
        self._end_check = end_check
        # With no declared size: give ``member.size`` the length once the digests
        # matched over the whole member (``_check_digests_if_complete``), or, with no
        # digest to check, once a read from the start that skips no byte finds the
        # end (``_note_end_seen``).
        self._fill_member = member if fill_size and expected_size is None else None
        # The member already lists a size, which may be too small (an LZMA Alone file's
        # first header), and this verifier has not replaced it yet. A member that lists
        # none owes no fill once another stream has given it one.
        self._replaces_size = (
            self._fill_member is not None and self._fill_member.size is not None
        )
        self._expected: dict[str, bytes] = {}
        self._hashers: dict[str, _IncrementalHasher] = {}
        self._digest_transforms: dict[str, Callable[[bytes], bytes]] = {}
        if digest_transforms:
            for key, transform in digest_transforms.items():
                self._digest_transforms[_algo_key(key)] = transform
        # Kept so a rewind to the start can begin each digest again (``note_seek``).
        self._hasher_factories: dict[str, Callable[[], _IncrementalHasher]] = {}
        for algorithm, value in expected.items():
            key = _algo_key(algorithm)
            factory = hasher_factory(key)
            if factory is None:
                message = (
                    f"Cannot verify digest {key!r} (unknown algorithm or backend "
                    f"not installed); skipping integrity check for it."
                )
                resolve_collector(collector).emit(
                    code=DiagnosticCode.DIGEST_UNVERIFIABLE,
                    message=message,
                    context=DigestContext(
                        archive_name=archive_name,
                        member_name=member.name if member is not None else "",
                        member_id=member._member_id if member is not None else None,
                        algorithm=key,
                        reason="unknown_algorithm_or_backend",
                    ),
                    member=member,
                    attach_to_member=member is not None,
                    logger=logger,
                )
                continue
            self._hasher_factories[key] = factory
            self._hashers[key] = factory()
            self._expected[key] = value
        for name, (value, factory) in (custom_digests or {}).items():
            key = _algo_key(name)
            assert key not in self._expected, (
                "the adapter renames a digest whose name the member already lists"
            )
            self._hasher_factories[key] = factory
            self._hashers[key] = factory()
            self._expected[key] = value
        # The length / over-run verdict has been given (``_conclude``).
        self._concluded = False
        # The digest verdict has been given: the hashers reached the end and matched.
        # Lags ``_concluded`` when a read skipped bytes (``_record_read``) and a later
        # read from at or behind the hashing frontier completes the hash.
        self._digest_checked = False
        self._pos = 0  # logical position (updated by read and seek)
        # Furthest position an actual read has reached — length / truncation / over-run
        # key off this, not seek-updated ``_pos``, so ``seek(declared_size)`` on a short
        # body cannot fabricate a clean end (ADR 0014). Reaching the declared size here
        # also marks the member length-verified, so a later seek past the end is cheap.
        self._furthest_read_pos = 0
        # The hashing frontier: the hashers have seen exactly ``[0, _hashed_to)``. Equal
        # to ``_furthest_read_pos`` until a read starts past it, after a seek that
        # jumped over bytes without decoding them; it then stays put, and a read that
        # starts at or behind it moves it on again (ADR 0014).
        self._hashed_to = 0
        # What the checks have proved, kept across a rewind (``_rearm``): the member's
        # bytes do not change, so a check that passed once stays passed. Read by the
        # stream's verification level (``proofs``).
        self._ended_clean = False
        self._digest_matched = False
        # This run (since the last ``_rearm``) read the inner to its own end: the
        # over-run probe got ``b""`` from a live inner. Unlike ``_ended_clean``, not
        # kept across a rewind, so it never vouches for a later run (``inner_ended``).
        self._probe_found_end = False
        # Where a size-unknown member was seen to end, once a read reached its end at
        # the read frontier. ``None`` until then, and unused with a declared size.
        self._end_seen: int | None = None

    def _rearm(self) -> None:
        """Put every check back to its state before the first read.

        Runs on a seek to position 0 (``note_seek``): the hashers start again, both
        frontiers go back to 0, and the concluded and digest-checked state is
        cleared, so a read from the start to the end after a rewind is verified as
        a first one is.
        """
        for key, factory in self._hasher_factories.items():
            self._hashers[key] = factory()
        self._concluded = False
        self._digest_checked = False
        self._pos = 0
        self._furthest_read_pos = 0
        self._hashed_to = 0
        self._hash_torn = False
        self._hashers_lost = False
        self._probed = _NOT_PROBED
        self._probing = False
        self._probe_lost = False
        self._end_seen = None
        self._probe_found_end = False
        self._leave(_NOTHING_OWED)

    def _note_end_seen(self, end: int) -> None:
        """Record that a read at the read frontier found the end of a size-unknown
        member, at ``end``.

        With ``fill_size``, the member's ``size`` becomes that position when every
        byte before it passed the hashers in order (the hashing frontier is there), the
        condition DR-4a keeps a digest under: a seek back keeps it, and so does a
        forward seek whose gap must be decoded anyway (``seek`` reads the gap through).
        A jump over bytes nothing decoded (an index, an accelerator) does not, until a
        seek back to the frontier and a read on to the end. The decoder's own end
        checks passed, since an error raises before the empty read that brings us here.
        """
        self._end_seen = end
        member = self._fill_member
        # A member with a digest is filled once the digest matches instead
        # (``_check_digests_if_complete``).
        if member is None or self._expected or self._hashed_to != end:
            return
        if self._end_check is not None:
            self._end_check(end)
        self._fill(member, end)

    def _fill(self, member: ArchiveMember, size: int) -> None:
        if member.size is None or self._replaces_size:
            member.size = size
        self._replaces_size = False
        member._size_unread = False

    @property
    def expected_algorithms(self) -> frozenset[str]:
        """The digests this verifier will actually check.

        Narrower than the ``expected`` it was built from: an algorithm with no
        hasher available is dropped at construction (with ``DIGEST_UNVERIFIABLE``).
        A caller that reads a stream *in order to* establish something from its
        digest — rather than checking one alongside a read it wanted anyway — must
        consult this, since a verifier left with nothing to check reports no fault.
        """
        return frozenset(self._expected)

    @property
    def _digest_pending(self) -> bool:
        """True while a digest is still to be checked (none has run yet)."""
        return bool(self._expected) and not self._digest_checked

    @property
    def _frontier_pending(self) -> bool:
        """True while the hashing frontier still decides something: a digest, or a fill.

        A size fill waits on the frontier as a digest does (``_note_end_seen``), so the
        deferred forward seek and the re-check after a later read serve it too.
        """
        member = self._fill_member
        return self._digest_pending or (
            member is not None
            # A member with a digest is filled by the digest verdict alone.
            and not self._expected
            and (member.size is None or self._replaces_size)
        )

    def _end(self) -> int | None:
        """The member's end: its declared size, or where it was seen to end."""
        if self._expected_size is not None:
            return self._expected_size
        return self._end_seen

    @property
    def digest_intact(self) -> bool | None:
        """Whether the stored digest has run, or will run on a read on to the end.

        ``None`` when this verifier checks no digest (a length-only backstop). False
        while the position sits past the hashing frontier and short of the end: a read
        on from there would skip bytes the hashers never saw. A seek back to the
        frontier or behind it makes it True again, even after such a read. So does a
        seek to the declared size before the member concluded, whose conclusion reads
        the gap from the frontier.
        """
        if not self._expected:
            return None
        owed = self._owed
        if (
            self._digest_checked
            or self._pos <= self._hashed_to
            or (owed is not None and owed.read_through is not None)
        ):
            return True
        end = self._end()
        if end is not None and self._hashed_to >= end:
            # Every byte is hashed; only the verdict is left.
            return True
        # At the declared size before concluding: the conclusion's gap read starts at
        # the read frontier, so it reaches the hashers only while the hashing frontier
        # still sits there, i.e. no read has skipped bytes yet (``_hash_span``).
        return (
            not self._concluded
            and self._expected_size is not None
            and self._pos >= self._expected_size
            and self._hashed_to == self._furthest_read_pos
        )

    @property
    def inner_ended(self) -> bool:
        """Whether this run (since the last rewind) read the inner to its own end: the
        verifier concluded clean and its over-run probe read ``b""`` from the live
        inner. Not with a bounded inner (no probe) or a source closed before the probe.
        A decoder that checks its content ran that check at that end."""
        return self._ended_clean and self._probe_found_end

    def proofs(self) -> VerificationProofs:
        """What this verifier has proved, for the stream's verification level."""
        return proofs_of(
            False,
            self._ended_clean,
            self._digest_matched,
            bool(self._expected),
            False,
            False,
            False,
        )

    @property
    def pos(self) -> int:
        return self._pos

    def tell(self, inner: BinaryIO) -> int:
        """The caller's position: the seek target while a read-through is due, the
        caller's position while a conclusion owes its restore seek, and behind the
        inner by the bytes held for a retry. With a verdict deferred to the next read,
        the probe past the declared size may have moved the inner a byte further than
        the caller read, and so it has when it found a byte or an interrupt took its
        answer (``_probe_moved_inner``). The inner is not asked where the position is
        known here."""
        owed = self._owed
        if owed is None:
            return self._pos if self._probe_moved_inner else inner.tell()
        if owed.read_through is not None:
            # The record's own target, not ``_pos``: ``seek`` commits the record
            # first, and an interrupt (Ctrl-C) can land before ``_pos`` follows.
            return owed.read_through[0]
        if owed.resume is not None:
            return owed.resume
        held = len(owed.held)
        if owed.deferred is not None or self._probe_moved_inner:
            return self._pos - held
        del owed  # the record holds bytes: not bound while inner.tell() can raise
        return inner.tell() - held

    @property
    def _probe_moved_inner(self) -> bool:
        """Whether the probe past the declared size has, or may have, left the inner a
        byte past what was read for the caller: it found a byte (``_probed``), or an
        interrupt took its answer (``_probe_lost``). Until a seek places the inner
        (``note_seek``), the caller's position is counted here, not asked of it."""
        return self._probe_lost or bool(
            isinstance(self._probed, bytes) and self._probed
        )

    def _caller_position(self, inner_at: int) -> int:
        """The caller's position with the inner at ``inner_at``: see :meth:`tell`."""
        owed = self._owing()
        if owed.read_through is not None:
            return owed.read_through[0]
        if owed.resume is not None:
            return owed.resume
        if owed.deferred is not None or self._probe_moved_inner:
            return self._pos - len(owed.held)
        return inner_at - len(owed.held)

    def _verify_digests(self) -> None:
        """Check every computable digest; raise on the first mismatch."""
        for algorithm, expected in self._expected.items():
            computed = self._hashers[algorithm].digest()
            transform = self._digest_transforms.get(algorithm)
            if transform is not None:
                computed = transform(computed)
            if computed != expected:
                message = (
                    f"Digest mismatch for {algorithm!r}: stored value does not match the "
                    f"decompressed content."
                )
                self._raise_mismatch(CorruptionError(message))

    def _raise_mismatch(self, mismatch: CorruptionError) -> NoReturn:
        """Raise ``mismatch``, a length or digest verdict, as ``digest_error`` maps it.

        The names are dropped after the raise: the raised error's traceback holds this
        frame, and a kept error must not hold itself through it.
        """
        try:
            if self._digest_error is None:
                raise mismatch
            error = self._digest_error(mismatch)
            try:
                if error is mismatch:
                    raise error
                raise error from mismatch
            finally:
                del error
        finally:
            del mismatch

    def _record_read(self, data: bytes) -> None:
        """Advance logical position and furthest-read position after a returning read.

        Only the part of ``data`` past the hashing frontier reaches the hashers: a read
        after a backward seek returns bytes they have already seen. A read that starts
        past the frontier leaves it where it is (``_hash_span``).
        """
        if not data:
            return
        start = self._pos
        self._pos = start + len(data)
        self._furthest_read_pos = max(self._furthest_read_pos, self._pos)
        self._hash_span(start, data)

    def _hash_span(self, start: int, data: bytes) -> None:
        """Hash the part of ``data`` (read from ``start``) past the hashing frontier.

        A span that starts past the frontier skips bytes the hashers never saw: it is
        not hashed and the frontier stays, so a later read from at or behind it can
        still complete the hash (ADR 0014). Length checks are not affected.
        """
        frontier = self._hashed_to
        end = start + len(data)
        if not start <= frontier < end or self._hash_torn or self._hashers_lost:
            return
        if not self._digest_pending:
            self._hashed_to = end
            return
        # 0 until the hashers start on the piece, 1 while they take it, 2 once every
        # one has it: what an interrupt (Ctrl-C) between two of these lines left.
        stage = 0
        try:
            if start < frontier:
                data = data[frontier - start :]
            stage = 1
            for hasher in self._hashers.values():
                hasher.update(data)
            stage = 2
            self._hashed_to = end
        except BaseException as exc:
            if stage == 2:
                # Every hasher has the piece: the frontier follows them.
                self._hashed_to = end
            elif stage == 1:
                if is_interrupt(exc):
                    # Some hashers took the piece and the others did not, or all
                    # did, and nothing says which: no digest of this pass can be
                    # trusted, and a read on to the end would return the data
                    # unchecked. Every read raises until a seek to 0 (``read``).
                    self._hashers_lost = True
                else:
                    # A hasher's own error: the hashers take no more bytes, and
                    # the digest goes unchecked. A seek to 0 starts them again.
                    self._hash_torn = True
            # At 0 nothing moved: the piece can be hashed again
            # (``_taken_through_interrupt``).
            raise

    def _check_digests_if_complete(self) -> None:
        checked = self._digest_checked
        settled = False
        try:
            try:
                self._check_digests_now()
            except Exception as exc:
                self._keep_verdict(exc)
                settled = True
                raise
            settled = True
        except BaseException as exc:
            if not settled and is_interrupt(exc):
                # ``_digest_checked`` is set before the verdict it stands for: an
                # interrupt (Ctrl-C) between the two, or one that took the place of
                # the verdict as it was raised or kept, would leave the digest
                # unjudged for good. Put back, the retry gives the verdict.
                self._digest_checked = checked
            raise

    def _check_digests_now(self) -> None:
        """Give the digest verdict once the hashers have seen the whole member.

        Runs after the length verdict: from ``_conclude``, and from a read after it
        that moves the hashing frontier (a seek back after a read that skipped bytes).
        """
        if not self._digest_pending:
            return
        end = self._end()
        if end is None or self._hashed_to < end:
            return
        self._digest_checked = True
        if self._expected_size is None and self._end_check is not None:
            self._end_check(end)
        self._verify_digests()
        self._digest_matched = True
        fill = self._fill_member
        if fill is not None:
            self._fill(fill, end)

    def _keep_verdict(self, exc: Exception) -> None:
        """Keep a verdict on the member's bytes, for every later read to raise again
        (``_Owed.kept``): a length or digest verdict, also one that ``digest_error``
        raised from the mismatch (``raised_from_corruption``). An error that says
        nothing about the bytes, such as an ``OSError`` from the caller's source, is
        not kept: the conclusion stays owed (``_conclude_now``), and the retry runs it
        again.

        The callers catch and re-raise themselves, not through a context manager:
        both run on every member's read path (once per member on a sequential
        read)."""
        owed = self._owing()
        if owed.kept is None and raised_from_corruption(exc):
            self._leave(owed._replace(kept=KeptError.of(exc)))

    def _conclude(self, inner: BinaryIO) -> None:
        concluded, checked = self._concluded, self._digest_checked
        settled = False
        try:
            try:
                self._conclude_now(inner)
            except Exception as exc:
                self._keep_verdict(exc)
                settled = True
                raise
            settled = True
        except BaseException as exc:
            if not settled and is_interrupt(exc):
                self._unconclude(concluded, checked, exc)
            raise

    def _unconclude(
        self, concluded: bool, checked: bool, interrupt: BaseException
    ) -> None:
        """Put the conclusion back as owed after an interrupt (Ctrl-C) stopped it
        before its verdict was given: returned clean, or raised and kept.

        ``_concluded`` and ``_digest_checked`` are set before the verdicts they stand
        for, and the interrupt can also take the place of a verdict as it is raised
        or kept. Left set, they would make the retry return the member's bytes with
        no length, over-run or digest verdict. The retry runs the conclusion again:
        the read frontier and the hashers are where the first attempt left them, and
        the over-run probe's answer is kept (``_probed``), so the same byte is judged.

        An interrupt that landed while the probe's read was out leaves its answer
        unknown, and a second probe would read the byte after it. Every later read
        then raises until a seek places the inner (``_probe_lost``), and the read
        that next reaches the end probes from there. Not for a stop of the caller's
        own (``lost_bytes_on_interrupt``), which the layer it passed through raises
        again.
        """
        self._concluded = concluded
        self._digest_checked = checked
        if self._probing:
            self._probing = False
            if self._probed is _NOT_PROBED and lost_bytes_on_interrupt(interrupt):
                self._probe_lost = True

    def _conclude_now(self, inner: BinaryIO) -> None:
        """Run end-of-stream checks once (read path only — never called from close).

        Short bodies raise :class:`~archivey.exceptions.TruncatedError` and digest
        mismatches raise :class:`~archivey.exceptions.CorruptionError`, unless
        ``digest_error`` maps them (:meth:`_raise_mismatch`). A short body
        that also carries a hash raises ``TruncatedError`` (best-effort: shortfall vs
        digest mismatch are not always separable). Length / over-run use
        :attr:`_furthest_read_pos` (bytes actually read), not seek-updated ``_pos``.
        Digests run only once the hashing frontier has reached the end; otherwise the
        digest verdict waits for a read that completes the hash
        (``_check_digests_if_complete``).

        When a seek jumped the logical position to/past the declared size without
        reading the intervening bytes, a complete member is indistinguishable from a
        short or long one. Rather than return ``b""`` and hide the fault, read the
        ``[_furthest_read_pos, expected_size)`` gap first, through the hashers when
        the hashing frontier sits at its start, then apply the same length and over-run
        checks, and on success restore the inner to the caller's position. Bounded by
        the declared size (a decompression-bomb cap).

        With no declared size, the read that concludes at the read frontier saw where
        the member ends. One at a position past it (a seek past the end) did not: the
        digests then wait, as they do after a read that skipped bytes.
        """
        expected_size = self._expected_size
        # The restore target a failed earlier attempt left, if any. The record is not
        # bound here: a verdict's traceback holds this frame, and the record may hold
        # bytes the raise withholds.
        left_resume = None if self._owed is None else self._owed.resume
        resume: int | None = None
        if (
            expected_size is not None
            and self._furthest_read_pos <= expected_size <= self._pos
            and self._furthest_read_pos != self._pos
        ):
            # The inner is not at the read frontier: a seek jumped to or past the
            # declared size. The gap left is read first (none when every byte was
            # read and only the probe is owed), so the probe runs at the declared size,
            # and the caller's position is restored last. A retry restores the first
            # attempt's position.
            resume = left_resume if left_resume is not None else inner.tell()
        try:
            if resume is not None and expected_size is not None:
                self._read_gap(inner, expected_size)
            past: bytes | None = None
            if expected_size is not None and self._furthest_read_pos >= expected_size:
                # Delivered the declared size; the underlying must have nothing more.
                # Any trailing byte is corruption independent of the checksum, so a
                # seek that reached the size must not silence it. This probe also
                # drains post-payload authenticators (e.g. WinZip AES HMAC).
                past = None if self._bounded else self._probe_once(inner)
            # Every inner call of the conclusion returned: the verdicts are given now.
            # An error from the inner before this point may be the caller's source
            # failing once, so the checks stay owed and the retry runs them again from
            # the read frontier, which the gap read advanced one hashed piece at a time.
            self._concluded = True
            if (
                expected_size is None
                and self._end_seen is None
                and self._pos == self._furthest_read_pos
            ):
                self._note_end_seen(self._pos)
            delivered = self._furthest_read_pos
            if expected_size is not None and delivered < expected_size:
                # Short of declared size by actual reads — TruncatedError even when a
                # hash is present (best-effort verdict). Seek alone cannot satisfy this
                # check. After a gap read the inner sits at that EOF (no restore — we
                # are raising).
                if delivered < self._pos and resume is None:
                    # A seek jumped past the bytes read, and the data ended before its
                    # target: how many bytes there are is not known here.
                    self._raise_mismatch(
                        TruncatedError(
                            "Decompressed content ended before its declared size of "
                            f"{expected_size} bytes."
                        )
                    )
                self._raise_mismatch(
                    TruncatedError(
                        f"Decompressed content ended after {delivered} of "
                        f"{expected_size} expected bytes."
                    )
                )
            if past:
                # The verdict on the bytes: a digest verdict left owed would raise it
                # again from the first read after a seek back, wherever that read ends.
                self._digest_checked = True
                self._raise_mismatch(
                    CorruptionError(
                        "Decompressed content exceeds its declared size of "
                        f"{expected_size} bytes."
                    )
                )
            self._check_digests_if_complete()
            # Committed with the clean end: a digest that fails leaves the flag unset.
            self._probe_found_end = past == b""
            self._ended_clean = True
            if resume is not None:
                # Last, after every verdict: a restore that fails leaves only the
                # inner's position off, past the declared size, where bounded reads
                # return b"" without asking the inner, and ``tell()`` reports the
                # restore target until a seek replaces it.
                inner.seek(resume)
        except BaseException:
            if resume is not None:
                self._leave(self._owing()._replace(resume=resume))
            raise
        if left_resume is not None:
            # Also when a retry found no gap left (a seek to exactly the declared size
            # whose probe failed): the caller's position is the inner's again.
            self._leave(self._owing()._replace(resume=None))

    def _probe_once(self, inner: BinaryIO) -> bytes | None:
        """:func:`_probe_past_declared`, whose answer a conclusion run again after an
        interrupt takes from the first attempt (``_unconclude``)."""
        probed = self._probed
        if not isinstance(probed, _NotProbed):
            return probed
        self._probing = True
        try:
            past = _probe_past_declared(inner)
        except BaseException as exc:
            if not is_interrupt(exc):
                # An error or a caller's stop, not an interrupt: the probe gave no
                # answer to keep, and the retry probes again.
                self._probing = False
            raise
        self._probed = past
        self._probing = False
        return past

    def _read_gap(self, inner: BinaryIO, expected_size: int) -> None:
        """Read ``[_furthest_read_pos, expected_size)`` for a conclusion after a seek
        that skipped it, through the hashers when the hashing frontier sits at its
        start. Bounded by the declared size (a decompression-bomb cap)."""
        inner.seek(self._furthest_read_pos)
        while self._furthest_read_pos < expected_size:
            want = min(_SIZED_DRAIN_CHUNK, expected_size - self._furthest_read_pos)
            piece = inner.read(want)
            if not piece:
                break
            self._hash_span(self._furthest_read_pos, piece)
            self._furthest_read_pos += len(piece)

    def _after_conclusion(self, data: bytes, *, at_eof: bool) -> bytes:
        """Record a read made after the length verdict; it may complete the hash.

        A read that skipped bytes concluded the length with the digest still pending.
        A read from at or behind the hashing frontier moves it on, and the one that
        brings it to the end gives the digest verdict, withholding its bytes on a
        mismatch as a first reaching read does. ``at_eof`` says the read reached the
        end of the inner (``read(-1)``, or an empty return).
        """
        self._record_read(data)
        if (
            at_eof
            and self._expected_size is None
            # A read that skipped bytes may have found the end first: reaching it
            # again from the frontier is what the fill waits for.
            and self._end_seen in (None, self._pos)
            and self._pos == self._furthest_read_pos
        ):
            self._note_end_seen(self._pos)
        try:
            self._check_digests_if_complete()
        except BaseException as exc:
            if self._defer(exc, data):
                return data
            del data  # withheld: the kept traceback must not pin it
            raise
        return data

    def _defer(self, exc: BaseException, data: bytes) -> bool:
        """Under :attr:`returns_failed_chunk`, keep ``exc`` for the next read to raise
        and tell the caller to return ``data``, the bytes of the read whose check
        failed. ``False`` when the read withholds them (the default), has none, or
        when ``exc`` is not a failure that may wait (:func:`deferrable_failure`)."""
        if not (
            self.returns_failed_chunk
            and data
            and isinstance(exc, Exception)
            and deferrable_failure(exc)
        ):
            return False
        # Without its traceback: the frames it names hold the chunk returned.
        self._leave(self._owing()._replace(deferred=exc.with_traceback(None)))
        return True

    def _hold_unless_verdict(self, exc: BaseException, data: bytes) -> None:
        """Keep ``data``, recorded and now withheld by ``exc``, for the retry to return
        first, unless ``exc`` is a verdict on the member's bytes."""
        if data and not raised_from_corruption(exc):
            owed = self._owing()
            self._leave(owed._replace(held=owed.held + data))

    def _serve_held(self, inner: BinaryIO, n: int) -> bytes:
        """Return the held bytes first, then read on for the rest of ``n``.

        Bytes held from a read that reached the declared size wait for the owed
        conclusion, as that read withheld them for it: a verdict withholds them for
        good, and any other error keeps them held.
        """
        held = self._owing().held
        if (
            not self._concluded
            and self._expected_size is not None
            and self._pos >= self._expected_size
        ):
            try:
                self._conclude(inner)
            except BaseException as exc:
                if raised_from_corruption(exc):
                    self._leave(self._owing()._replace(held=b""))
                    if self._defer(exc, held):
                        if 0 < n < len(held):
                            self._leave(
                                self._owing()._replace(
                                    held=held[n:], held_before_verdict=True
                                )
                            )
                            return held[:n]
                        return held
                    del held  # withheld: the kept traceback must not pin it
                raise
        if 0 < n <= len(held):
            self._leave(self._owing()._replace(held=held[n:]))
            return held[:n]
        before = self._pos
        rest = b""
        try:
            # The plain path, not ``read``: the held bytes stay owed until it returns,
            # and bytes it holds on a failure go after them, in order.
            rest = self._read_plain(inner, -1 if n < 0 else n - len(held))
            self._leave(self._owing()._replace(held=b""))
        except BaseException as exc:
            now = self._owing().held
            if raised_from_corruption(exc):
                # A verdict withholds the held bytes for good.
                self._leave(self._owing()._replace(held=b""))
            elif rest and now is held:
                # An interrupt (Ctrl-C) after the plain read returned: its bytes are
                # counted, so they are held after the others.
                self._leave(self._owing()._replace(held=held + rest))
            elif (
                not rest
                and self._pos - before > len(now) - len(held)
                and lost_bytes_on_interrupt(exc)
            ):
                # An interrupt after the plain read counted bytes and before it
                # returned them: they are in neither the hold nor a result.
                self._position_lost = True
            del held, now, rest  # withheld: the raise's traceback must not pin them
            raise
        return held + rest

    def _read_sized_all(self, inner: BinaryIO) -> bytes:
        """Drain to genuine EOF in bounded steps, capped by the declared size.

        ``expected_size`` is a decompression-bomb bound: do **not** delegate to
        ``inner.read(-1)``, which would pull an over-long adversarial payload into
        RAM. A single ``inner.read(remaining)`` is also insufficient — ``BinaryIO``
        may short-read without EOF — so this loop re-asks until empty. Unlike a
        bounded ``read(n)``, continuing past a short is *wanted* here: this call
        drains to EOF, so a decoder's deferred truncation belongs in it.

        On digest / over-run fault the verdict raises here and returns no bytes
        (withhold), matching ADR 0014's size-declared reaching-read rule.
        """
        assert self._expected_size is not None
        chunks: list[bytes] = []
        start = self._pos
        piece = b""
        count = 0
        asked = False
        try:
            while self._pos < self._expected_size:
                remaining = self._expected_size - self._pos
                want = min(_SIZED_DRAIN_CHUNK, remaining)
                # Cleared, then the count taken, before the read: the handler below
                # tells a piece that was read and not collected by these two.
                piece = b""
                count = len(chunks)
                # An error from the inner propagates as itself: the translator above
                # this verifier classifies it, as on the bounded path in read().
                # Relabelling every raw error as TruncatedError here would make a
                # corrupt deflate body read as truncated through read() and as
                # corrupt through read(n). The checks stay armed for a retry.
                asked = True
                piece = inner.read(want)
                asked = False
                if not piece:
                    break
                chunks.append(piece)
                self._record_read(piece)
            # EOF verdict in this complete-stream call — raise withholds the body.
            if not self._concluded:
                self._conclude(inner)
            # Inside the ``try``: an interrupt here would lose the whole read.
            return b"".join(chunks)
        except BaseException as exc:
            # The raise withholds these bytes. A verdict on them withholds them for
            # good; any other error keeps them for the retry (``_Owed.held``). Either
            # way its traceback keeps this frame alive for as long as the caller keeps
            # the error: let the list and the last piece go.
            taken = self._taken_through_interrupt(start, chunks, piece, count)
            chunks.clear()
            self._hold_unless_verdict(exc, taken)
            del taken
            if asked and not piece:
                self._refuse_if_read_ran_on(inner, exc)
            piece = b""
            raise

    def _refuse_if_read_ran_on(self, inner: BinaryIO, interrupt: BaseException) -> None:
        """After an interrupt (Ctrl-C) stopped a read while it asked the inner for
        bytes and before it had counted them: refuse every later read unless the
        inner still stands where the bytes taken so far end. The two loops of a
        whole read call it for the step they were in; every other read of the inner
        on the read path marks its window (``_asking``), and ``read`` calls it.

        The interrupt can land inside the inner's read after its source moved, or
        as the read returns, before the piece is stored. Those bytes are in neither
        the hold nor the count, so a retry that returned the held bytes and read on
        would skip them: sound data called short, or bytes from another place. With
        nothing owed and no conclusion, ``_follow_after_interrupt`` answers this by
        counting from where the inner stands. With bytes held, or after a
        conclusion, it does not look, and there is no contiguous retry: every later
        read raises until a seek places the inner. So does one over an inner that
        cannot say where it stands, whether or not it moved.
        """
        if (self._owed is None and not self._concluded) or not lost_bytes_on_interrupt(
            interrupt
        ):
            return
        owed = self._owed
        if owed is not None and (
            owed.read_through is not None or owed.resume is not None
        ):
            # The inner is knowingly somewhere else, and the retry seeks it first
            # (``_settle_read_through``, ``_read_gap``).
            return
        del owed  # the record may hold bytes: not bound while the raise propagates
        try:
            moved = inner.tell() > self._pos
        except Exception:  # noqa: BLE001 - the interrupt propagates
            moved = True
        if moved:
            self._position_lost = True

    def _taken_through_interrupt(
        self, start: int, chunks: list[bytes], piece: bytes, count: int
    ) -> bytes:
        """Every byte a loop of reads took from the inner since the position was
        ``start``, recorded: what the raise that stopped the loop withholds.

        An interrupt (Ctrl-C) can stop the loop after the inner gave ``piece`` and
        before it was collected in ``chunks``, or after it was collected and before
        it was recorded. The bytes held for the retry must be all that the inner
        gave, or the retry returns bytes from another place, with a digest that
        passes (the hashers saw every piece), or calls sound data short. ``count``
        is the length of ``chunks`` taken before the read, with ``piece`` cleared
        before that: a piece and a list still that long is a piece not collected.
        ``_pos`` moves in one store (``_record_read``), so it says whether the last
        piece was recorded.
        """
        if piece and len(chunks) == count:
            chunks.append(piece)
        taken = b"".join(chunks)
        end = start + len(taken)
        if self._pos < end:
            self._record_read(taken[self._pos - start :])
        else:
            # Recorded, perhaps stopped between the lines of the record.
            self._furthest_read_pos = max(self._furthest_read_pos, end)
            self._hash_span(start, taken)
        return taken

    def _read_toward_kept_verdict(
        self, inner: BinaryIO, n: int, kept: KeptError
    ) -> bytes:
        """Read after a seek that followed a kept verdict: pass the bytes through, and
        raise the verdict again from the read that reaches the end, withholding its
        bytes (under :attr:`returns_failed_chunk`, return them, and the next read
        raises it).

        The kept verdict stands through the read: a verdict the read finds is not
        kept in its place (``_keep_verdict``), and one it defers is dropped for it."""
        try:
            data = self._read_on(inner, n)
        except BaseException as exc:
            if not raised_from_corruption(exc):
                raise
            # A read past the verdict may hash bytes it already refused (an
            # over-run's tail) and find a mismatch of its own: raise the kept one.
            self._leave(self._owing()._replace(deferred=None, rewound=False))
            kept.raise_again()
        # Bytes still held (an interrupted whole read's) are before the end.
        reached_end = (
            n < 0 or len(data) < n or (self._at_end() and not self._owing().held)
        )
        self._leave(self._owing()._replace(deferred=None, rewound=not reached_end))
        if reached_end:
            if self.returns_failed_chunk and data:
                return data
            del data  # withheld: the raise's traceback must not pin it
            kept.raise_again()
        return data

    def _at_end(self) -> bool:
        """Whether the position is at or past the member's known end."""
        end = self._end()
        return end is not None and self._pos >= end

    def read(self, inner: BinaryIO, n: int | None = -1) -> bytes:
        """Read from ``inner``, update digests/bounds, and verify on clean EOF.

        Bounded ``read(n)`` is full-count by way of one ``inner.read`` — the inner is
        fill-or-EOF, and a short non-empty return is a terminal boundary to forward
        rather than retry (ADR 0014). A size-declared reaching read that fails
        digest / over-run raises and returns no bytes for that call.
        """
        # ``None`` reads to EOF, as on any ``io`` stream.
        if n is None:
            n = -1
        # read(0) is a no-op — never treat it as EOF (stdlib file / BytesIO contract).
        if n == 0:
            return b""
        # The record of what is owed is not bound in this frame, nor in the frames
        # below that delegate: a verdict's traceback holds them, and the record may
        # hold bytes the raise withholds.
        if self._position_lost:
            raise ArchiveyUsageError(
                "Cannot read on in this stream: an interrupt stopped a read part way, "
                "and the stream below cannot say how many bytes that read took. Seek, "
                "or open the stream again."
            )
        if self._probe_lost:
            raise ArchiveyUsageError(
                "Cannot read on in this stream: an interrupt stopped the check past "
                "its declared size, so the answer of that check is not known. Seek, or "
                "open the stream again."
            )
        if self._hashers_lost:
            raise ArchiveyUsageError(
                "Cannot read on in this stream: an interrupt stopped the checksum of "
                "its data part way, so the data can no longer be checked. Seek to the "
                "start, or open the stream again."
            )
        try:
            if self._owed is not None:
                return self._read_owed(inner, n)
            return self._read_plain(inner, n)
        except BaseException as exc:
            self._inner_needs_seek = True
            asking, self._asking = self._asking, False
            if is_interrupt(exc):
                self._follow_after_interrupt(inner, exc)
                if asking:
                    # With something owed or after the conclusion, the follow above
                    # does not look at the inner.
                    self._refuse_if_read_ran_on(inner, exc)
            raise

    def _follow_after_interrupt(
        self, inner: BinaryIO, interrupt: BaseException
    ) -> None:
        """Count from where ``inner`` stands, after an interrupt (Ctrl-C) stopped a
        read. It can land after the inner gave bytes and before they were recorded:
        the caller never got them, and the position here must not stay behind the
        inner, or the next read would be recorded at the wrong offset (a digest or a
        length verdict on bytes that are sound). The lost bytes were read, so the
        length checks count them; the hashers never saw them, so the digest waits
        for a seek back, as after any read that skipped bytes.

        Not while something is owed or after the conclusion, where the inner is
        knowingly somewhere else (``tell``).

        An inner that cannot say where it stands (a pipe, a take of a forward walk)
        leaves nothing to count from: every later read raises until a seek places
        the inner, as the ratio check over such a stream does
        (``bomb_tracker._RatioCheck._after_interrupt``). Not for a stop of the
        caller's own (``lost_bytes_on_interrupt``), which the layer it passed
        through raises again.
        """
        if (
            self._owed is not None
            or self._concluded
            # A conclusion put back as owed: its probe moved the inner past the end.
            # A seek since then placed the inner and dropped the answer (``note_seek``).
            or self._probed is not _NOT_PROBED
            or self._position_lost
            or self._probe_lost
        ):
            return
        try:
            after = inner.tell()
        except Exception:  # noqa: BLE001 - the interrupt propagates
            if lost_bytes_on_interrupt(interrupt):
                self._position_lost = True
            return
        if after > self._pos:
            self._pos = after
            self._furthest_read_pos = max(self._furthest_read_pos, after)

    def _read_owed(self, inner: BinaryIO, n: int) -> bytes:
        """A read while something is owed: first what a failed or deferred call left,
        in the order the caller is owed it, then the plain path."""
        owed = self._owing()
        if owed.held_before_verdict:
            # The rest of a failed chunk, before the verdict deferred for it.
            held = owed.held
            chunk = held if n < 0 else held[:n]
            rest = held[len(chunk) :]
            self._leave(owed._replace(held=rest, held_before_verdict=bool(rest)))
            return chunk
        deferred, kept, rewound = owed.deferred, owed.kept, owed.rewound
        del owed
        if deferred is not None:
            self._leave(self._owing()._replace(deferred=None))
            raise deferred
        if kept is not None:
            if not rewound:
                kept.raise_again()
            return self._read_toward_kept_verdict(inner, n, kept)
        return self._read_on(inner, n)

    def _read_on(self, inner: BinaryIO, n: int) -> bytes:
        """A read past any verdict owed: held bytes first, then a deferred seek's
        read-through, then the plain path."""
        owed = self._owing()
        held, due = bool(owed.held), owed.read_through
        del owed
        if held:
            return self._serve_held(inner, n)
        if due is not None:
            self._settle_read_through(inner, due)
        return self._read_plain(inner, n)

    def _read_capped_all(self, inner: BinaryIO) -> bytes:
        """A whole read after the length verdict, capped at the declared size: after
        an over-run verdict and a seek, the inner still holds the bytes the verdict
        refused. In bounded steps, as ``_read_sized_all`` drains: the declared size
        is a header's word, not a size to hand to one read.

        One guard runs from the first read to the ``return``: an interrupt after
        the loop, before the bytes are recorded, would otherwise leave the inner at
        the declared end and the position at the seek's target, and the next read
        would hand over the bytes past the declared size."""
        assert self._expected_size is not None
        pieces: list[bytes] = []
        end = self._expected_size
        start = at = self._pos
        piece = b""
        count = 0
        asked = False
        try:
            while at < end:
                # As ``_read_sized_all`` tells a piece not collected.
                piece = b""
                count = len(pieces)
                asked = True
                piece = inner.read(min(_SIZED_DRAIN_CHUNK, end - at))
                asked = False
                if not piece:
                    break
                pieces.append(piece)
                at += len(piece)
            data = b"".join(pieces)
            if self._frontier_pending:
                return self._after_conclusion(data, at_eof=True)
            if data:
                self._record_read(data)
            return data
        except BaseException as exc:
            # As ``_read_sized_all``: the steps already read are the retry's. Their
            # record is finished here when the interrupt stopped it, or came before
            # it. A verdict on them (the digest's, from ``_after_conclusion``)
            # withholds them for good.
            taken = self._taken_through_interrupt(start, pieces, piece, count)
            pieces.clear()
            data = b""
            self._hold_unless_verdict(exc, taken)
            del taken
            if asked and not piece:
                self._refuse_if_read_ran_on(inner, exc)
            piece = b""
            raise

    def _read_plain(self, inner: BinaryIO, n: int) -> bytes:
        """A read with nothing owed before it (``n`` is not 0)."""
        if n < 0:
            # Complete-stream read: include the EOF verdict in this call.
            if self._expected_size is not None and not self._concluded:
                return self._read_sized_all(inner)
            if self._concluded and self._expected_size is not None:
                return self._read_capped_all(inner)
            self._asking = True
            data = inner.read(-1)
            if self._concluded and self._frontier_pending:
                try:
                    data = self._after_conclusion(data, at_eof=True)
                    self._asking = False
                    return data
                except BaseException:
                    del data  # withheld: the raise's traceback must not pin it
                    raise
            before = self._pos
            try:
                # The handler below counts the bytes when an interrupt stops this.
                self._asking = False
                if data:
                    self._record_read(data)
                if not self._concluded:
                    self._conclude(inner)
                # Inside the ``try``: an interrupt here would lose the whole read.
                return data
            except BaseException as exc:
                # Recorded here when an interrupt stopped the record above.
                taken = self._taken_through_interrupt(
                    before, [data] if data else [], b"", 0
                )
                del data  # withheld: the kept traceback must not pin it
                self._hold_unless_verdict(exc, taken)
                del taken
                raise

        # Bounded full-count read.
        if self._concluded:
            if self._expected_size is not None and self._pos >= self._expected_size:
                # At or past the declared size after the length verdict: the end, as
                # read(-1) would find it. Reading the inner again would hand over the
                # bytes of a broken ``bounded`` promise, or ask once more for an end
                # the verdict already saw. A verdict the frontier still owes (a digest
                # check an interrupt stopped) is given here, as ``_read_capped_all``
                # gives it: no read reports the end before it.
                if self._frontier_pending:
                    return self._after_conclusion(b"", at_eof=True)
                return b""
            want = n
            if self._expected_size is not None:
                # Capped, as above: no byte past the declared size.
                want = min(n, self._expected_size - self._pos)
            self._asking = True
            data = inner.read(want)
            if self._frontier_pending:
                try:
                    data = self._after_conclusion(data, at_eof=not data)
                    self._asking = False
                    return data
                except BaseException:
                    del data  # withheld: the raise's traceback must not pin it
                    raise
            # Keep the position, so the cap and the end hold on the next read.
            self._pos += len(data)
            self._asking = False
            return data

        want = n
        reaches_declared = False
        if self._expected_size is not None:
            remaining = self._expected_size - self._pos
            if remaining <= 0:
                # Declared size 0 read from the start, or a seek at/past the declared
                # size (a sequential read reaching the size verifies inline): conclude
                # here, reading any seek-skipped gap rather than trusting the seek.
                self._conclude(inner)
                return b""
            want = min(n, remaining)
            reaches_declared = want == remaining

        # Marked until the bytes are counted: an interrupt in between, with
        # something owed, is answered in ``read`` (``_refuse_if_read_ran_on``).
        self._asking = True
        data = inner.read(want)

        if data:
            self._record_read(data)
            self._asking = False
            if (
                reaches_declared
                and self._expected_size is not None
                and self._furthest_read_pos >= self._expected_size
            ):
                # Size-declared verifying event: withhold this chunk on fault.
                try:
                    self._conclude(inner)
                except BaseException as exc:
                    if self._defer(exc, data):
                        return data
                    self._hold_unless_verdict(exc, data)
                    del data  # withheld: the kept traceback must not pin it
                    raise
            return data

        self._asking = False
        # Empty: size-unknown digest / truncation-shaped terminal read.
        if not self._concluded:
            self._conclude(inner)
        return data

    def seek(self, inner: BinaryIO, offset: int, whence: int = 0) -> int:
        """Seek, keeping the checksum when reaching the target decodes the gap anyway.

        A forward seek past the hashing frontier on a decompressing inner decodes every
        byte between its resume point and the target. When that resume point is at or
        before the frontier (``nearest_resume_offset``), the skipped bytes cost the
        same whether the inner discards them or this verifier reads them. The seek
        then leaves the inner where it is and records the target; the next read reads
        the gap through the hashers first (``_settle_read_through``). The seek stays
        lazy: a later seek replaces the target, and a member closed with no read
        decodes nothing. The hashers see the first pass over each byte only: bytes
        read again after a seek back are not checked again.

        Every other seek is passed on (``note_seek``), and so is a seek after a call
        that raised: the inner may repeat its error until it is sought. One to or behind
        the frontier keeps the checksum. So does one to or past the declared size: the
        read that concludes reads the gap through the hashers (``_conclude``), so the
        seek need not, and a ``seek(0, SEEK_END)`` that a caller undoes stays as cheap
        as the inner makes it. A seek past the frontier that the inner can jump (a seek
        index, an accelerator, a stored or decrypt-only member) or cannot price
        pauses the checksum once a read skips the gap (``_record_read``): a seek back
        to the frontier or behind it, then a read on to the end, completes it.
        """
        self._raised_seek_noted = False
        owed = self._owing()
        due = owed.read_through
        if due is not None:
            # The record is what an interrupted ``seek`` committed: ``_pos`` follows.
            self._pos = due[0]
        caller_behind = (
            bool(owed.held)
            or owed.resume is not None
            or owed.deferred is not None
            or self._probe_moved_inner
        )
        del owed  # a raise below must not pin the held bytes through this frame
        # Where the inner was, taken while anything is owed: what is owed goes once
        # the inner has moved (``note_seek``); a seek that raised without moving
        # leaves it as it was.
        seek_from = self._inner_position_if_owing(inner)
        if caller_behind and whence == 1:
            # The inner is not where the caller is: a relative seek is the caller's.
            offset, whence = max(self.tell(inner) + offset, 0), 0
        if whence == 2 and offset < 0 and self._expected_size is not None:
            # Counted from the declared size, where the reads end. The inner would count
            # from where its data ends, which in a damaged member is another place, and
            # would answer or raise by how it finds that place.
            offset, whence = max(self._expected_size + offset, 0), 0
        target = self._seek_target(offset, whence)
        end = self._end()
        planned: BaseException | None = None
        if (
            target is not None
            and target > self._hashed_to
            # Parked past the frontier (a jump, or the end already found there):
            # reaching the frontier again would mean a rewind, not a decode forward.
            and (self._pos <= self._hashed_to or due is not None)
            and (end is None or target < end)
            and self._frontier_pending
            and not self._inner_needs_seek
        ):
            # A report the planning escalated (an index build) is this seek's: it
            # raises once the seek has moved, as the inner's own seek raises it.
            resume, planned = ask_seek_resume_offset(inner, target)
            if resume is not None and resume <= self._hashed_to:
                left_at = due[1] if due is not None else self._pos
                # ``read`` serves held bytes before it settles a read-through: they go.
                # The record is committed in one assignment and ``_pos`` follows it:
                # an interrupt (Ctrl-C) between the two leaves the read-through due,
                # and ``tell`` and the next read go by the record. The other order
                # would leave ``_pos`` at the target with the inner still behind it.
                owing = self._owing()
                self._leave(
                    owing._replace(
                        held=b"",
                        held_before_verdict=False,
                        resume=None,
                        read_through=(target, left_at),
                        rewound=owing.kept is not None,
                    )
                )
                del owing
                self._pos = target
                if planned is not None:
                    raise planned
                return target
        if due is not None and target is not None and whence == 1:
            # The inner is still where the deferred seek left it, not at ``_pos``: a
            # relative ``whence`` must not apply to it as given. ``SEEK_CUR`` stays
            # relative to where the inner is, so a target before 0 is the inner's to
            # clamp or refuse, as it would be with no deferred seek.
            offset = target - due[1]
        moved = False
        try:
            result = inner.seek(offset, whence)
            moved = True
            self._inner_needs_seek = False
            self.note_seek(result)
        except BaseException as exc:
            # Any raise of the inner's seek, Ctrl-C included: the state follows the
            # inner, which may have moved before the raise. So does an interrupt
            # after it returned, before the new position was recorded here.
            if not moved or is_interrupt(exc):
                self._note_raised_seek(inner, seek_from)
            raise
        if planned is not None:
            raise planned
        return result

    def decode_to(self, inner: BinaryIO, target: int) -> int:
        """Move forward to ``target`` and report where the data ends (``decode_to``),
        recorded as a seek passed on is (``note_seek``).

        The bytes moved over are not hashed, as after any seek past the frontier, and
        no length verdict is given: like a seek, this move reads nothing the caller
        gets. A read that reaches the end afterwards gives the verdicts.
        """
        self._raised_seek_noted = False
        seek_from = self._inner_position_if_owing(inner)
        moved = False
        try:
            result = decode_to(inner, target)
            moved = True
            self._inner_needs_seek = False
            self.note_seek(result)
        except BaseException as exc:
            # As in ``seek``: the state follows the inner.
            if not moved or is_interrupt(exc):
                self._note_raised_seek(inner, seek_from)
            raise
        return result

    def _seek_target(self, offset: int, whence: int) -> int | None:
        """The position a seek asks for, or ``None`` when it needs the unknown size."""
        if whence == 0:
            return offset
        if whence == 1:
            return self._pos + offset
        if self._expected_size is not None:
            return self._expected_size + offset
        return None

    def _settle_read_through(self, inner: BinaryIO, due: tuple[int, int]) -> None:
        """Read and hash from the frontier up to a deferred seek's target.

        The target is short of the declared size (``seek`` sends the rest to
        ``_conclude``), so this read never concludes. An error from the inner
        propagates from the read that settles, as it would had the inner's own lazy
        seek decoded the same bytes there, and the read-through stays due: a retry
        reads the rest of the gap through the hashers. With no declared size, reaching the
        end first is recorded, so the position past it skips no byte. The inner ends
        with a seek to the target. The bytes between the hashing frontier and the read
        frontier may have been read once already, by a read that skipped bytes before
        them; they are hashed now all the same.
        """
        target, at = due
        try:
            if at < self._hashed_to:
                # Behind the frontier after a backward seek: let the inner reach the
                # frontier its own cheapest way, then read on from there.
                at = inner.seek(self._hashed_to)
            while at < target:
                piece = inner.read(min(_SIZED_DRAIN_CHUNK, target - at))
                if not piece:
                    if at == self._furthest_read_pos:
                        self._note_end_seen(at)
                    break
                self._furthest_read_pos = max(self._furthest_read_pos, at + len(piece))
                self._hash_span(at, piece)
                at += len(piece)
            result = inner.seek(target)
        except BaseException as exc:
            # Still due: a retry reads the rest of the gap through the hashers, from
            # where this one stopped, then lands on the caller's target (also when
            # only the last seek failed). ``tell()`` reports the target meanwhile.
            if is_interrupt(exc):
                # An interrupt (Ctrl-C) can land after the inner gave a piece and
                # before ``at`` counted it. The retry must read on from where the
                # inner is: a piece recorded at the old ``at`` would be hashed as
                # other bytes, a digest verdict on sound data. Past the frontier
                # nothing is hashed (``_hash_span``), so the digest waits for a seek
                # back; where the inner cannot say, the hashers take no more.
                try:
                    at = inner.tell()
                except Exception:  # noqa: BLE001 - the interrupt propagates
                    self._hash_torn = True
                else:
                    self._furthest_read_pos = max(self._furthest_read_pos, at)
            self._leave(self._owing()._replace(read_through=(target, at)))
            raise
        self._pos = result
        self._leave(self._owing()._replace(read_through=None))

    def note_seek(self, result: int) -> None:
        """Update the position after a successful (or raised but moved) inner seek.

        A seek to position 0 re-arms every check (``_rearm``): the hashers start again
        and the frontiers, concluded and digest-checked state are cleared, so a read
        from 0 to the end is verified as a first read is, digests included. Any other
        seek only moves the position: the hashers cover ``[0, frontier)``, a read from
        at or behind the frontier hashes only what lies past it, and a read that starts
        past it pauses the **checksum** until a read from at or behind the frontier
        again (``_record_read``). Length / truncation / over-run checks stay enabled and
        key off bytes actually read (``_furthest_read_pos``); a seek that jumps to/past
        the declared size has the skipped gap read back and a byte probed past the size
        at conclusion (``_conclude``), so ``seek(declared_size)`` cannot silence
        truncation (short) or over-run (long) (ADR 0014).
        """
        self._position_lost = False  # the inner placed itself
        if result == 0:
            self._rearm()
            return
        # The inner is placed, so a probe's kept answer no longer says where it
        # stands: the read that next reaches the declared size probes again.
        self._probed = _NOT_PROBED
        self._probing = False
        self._probe_lost = False
        owed = self._owed
        if owed is not None:
            # The caller's new position replaces a deferred seek, a failed
            # conclusion's restore target and the bytes held for a retry. A deferred
            # verdict still raises from the next read, and a kept one is rewound.
            self._leave(
                _Owed(
                    deferred=owed.deferred,
                    kept=owed.kept,
                    rewound=owed.kept is not None,
                )
            )
        self._pos = result

    def _inner_position_if_owing(self, inner: BinaryIO) -> int | None:
        """Where ``inner`` is before a move, taken only while something is owed (so
        never on the plain path), for :meth:`_note_raised_seek`; ``None`` when it
        cannot say."""
        if self._owed is None:
            return None
        with suppress(Exception):
            return inner.tell()
        return None

    def _note_raised_seek(self, inner: BinaryIO, seek_from: int | None) -> None:
        """Follow the inner after its seek raised: a seek can raise after it moved (a
        decompressor stream raises an escalated report once its own seek has
        finished), and a caller that catches the error reads on from there. One that
        left the inner at ``seek_from``, where it started, moved nothing and keeps
        what is owed. An inner that cannot say where it is changes nothing either;
        the seek's own error is the one that propagates."""
        self._raised_seek_at = None
        self._raised_seek_noted = True
        self._inner_needs_seek = True
        try:
            after = inner.tell()
        except Exception:  # noqa: BLE001 - the seek's own error propagates instead
            return
        if after != seek_from:
            self.note_seek(after)
            self._raised_seek_at = after
        else:
            self._raised_seek_at = self._caller_position(after)

    def finish_on_close(self, inner: BinaryIO) -> None:
        """Close ``inner`` — teardown only, never a content-fault surface.

        Every content verdict (digest mismatch, hash-less short, over-length) fires
        from a completing read. ``close`` therefore does **not** read, probe, or
        drain the inner to force a late verdict — a partial read before clean EOF is
        a deliberate abandon with no verdict. A teardown error raised by
        ``inner.close()`` itself (a subprocess exit code, ``OSError``) still
        propagates. WinZip AES HMAC is a content verdict and fires from the
        completing read, not from ``close`` (ADR 0014).
        """
        inner.close()


def position_after_raised_seek(
    verifier: MemberVerifier | None, inner: BinaryIO, *, verifier_seeked: bool
) -> int | None:
    """The caller's position after a seek on ``inner`` raised, or ``None`` when
    ``inner`` cannot say where it is.

    A seek can raise after it moved: a decompressor stream raises an escalated report
    once its own seek has finished (see ``DecompressorStream``), so a caller that
    catches it reads on from the new position. ``verifier`` has already followed the
    inner (``MemberVerifier.seek``) from one position query; with
    ``verifier_seeked`` (the raise came from the verifier's seek) that answer is
    taken, so the inner is not asked again: a second query can fail where the first
    did not. When the raise came before the verifier's seek, or from a part of it
    that made no such query, the verifier is asked.
    """
    if verifier is not None and verifier_seeked and verifier._raised_seek_noted:
        verifier._raised_seek_noted = False
        return verifier._raised_seek_at
    try:
        return inner.tell() if verifier is None else verifier.tell(inner)
    except Exception:  # noqa: BLE001 - the seek's own error propagates instead
        return None


def ask_digest_intact(stream: object) -> bool | None:
    """Ask ``stream`` whether the digest its verifier checks can still run.

    Duck-typed on a ``_digest_intact()`` method, as :func:`ask_resume_offset` is on
    ``nearest_resume_offset``: :class:`VerifyingStream` and an ``ArchiveStream`` with
    a fused verifier answer (see :attr:`MemberVerifier.digest_intact`). Private, so
    the public ``ArchiveStream`` gains no published method. ``None`` means the stream
    cannot say: it has no verifier, or one that checks no digest.
    """
    ask = getattr(stream, "_digest_intact", None)
    if ask is None:
        return None
    answer = ask()
    return answer if isinstance(answer, bool) else None


def needs_member_verifier(
    expected: _ExpectedHashes | None,
    expected_size: int | None,
    member: ArchiveMember | None,
    fill_size: bool,
    custom_digests: CustomDigests | None,
) -> bool:
    """Whether :func:`build_member_verifier` has any check or size-fill to run."""
    return bool(
        expected
        or custom_digests
        or expected_size is not None
        or (fill_size and member is not None)
    )


def build_member_verifier(
    expected: _ExpectedHashes | None,
    *,
    expected_size: int | None = None,
    collector: DiagnosticCollector | None = None,
    member: ArchiveMember | None = None,
    archive_name: str | None = None,
    digest_transforms: _DigestTransforms | None = None,
    end_check: Callable[[int], None] | None = None,
    fill_size: bool = False,
    custom_digests: CustomDigests | None = None,
    bounded: bool = False,
    digest_error: Callable[[CorruptionError], ArchiveyError] | None = None,
) -> MemberVerifier | None:
    """Return a :class:`MemberVerifier` when there is something to check, else ``None``.

    ``fill_size`` with a ``member`` and no ``expected_size`` is something to do: the
    verifier sets ``member.size`` when a read that skipped no byte reaches the end.

    Building the verifier emits only ``DIGEST_UNVERIFIABLE``, once for each entry of
    ``expected`` that has no hasher. A lazy ``ArchiveStream`` that builds its own
    verifier relies on that: it enters its diagnostic scope for the build only when
    ``expected`` is non-empty.
    """
    if not needs_member_verifier(
        expected, expected_size, member, fill_size, custom_digests
    ):
        return None
    hashes = expected if expected is not None else {}
    fills = fill_size and member is not None and expected_size is None
    return MemberVerifier(
        hashes,
        expected_size=expected_size,
        collector=collector,
        member=member,
        archive_name=archive_name,
        digest_transforms=digest_transforms,
        end_check=end_check,
        fill_size=fills,
        custom_digests=custom_digests,
        bounded=bounded,
        digest_error=digest_error,
    )


class VerifyingStream(ReadOnlyIOStream):
    """Wrap ``inner`` and verify digests/length via a :class:`MemberVerifier`.

    For checks that must sit below another wrapper: the length backstop over an
    accelerated codec (``rapidgzip_select``), and the CRC under ZIP's wrapper for a
    ZipCrypto member whose password only that CRC confirms (``zip.reader``), and
    tests. Member backends otherwise fuse the same verifier into
    :class:`~archivey.internal.streams.archive_stream.ArchiveStreamImpl`.
    """

    def __init__(
        self,
        inner: BinaryIO,
        expected: _ExpectedHashes,
        *,
        expected_size: int | None = None,
        collector: DiagnosticCollector | None = None,
        member: ArchiveMember | None = None,
        archive_name: str | None = None,
        digest_transforms: _DigestTransforms | None = None,
    ) -> None:
        super().__init__()
        self._inner = inner
        # This wrapper is used explicitly (see the class docstring), so it always
        # owns a verifier even when there is nothing to check — unlike the fused path,
        # which uses ``build_member_verifier`` to skip the wrapper entirely in that case.
        try:
            self._verifier = MemberVerifier(
                expected,
                expected_size=expected_size,
                collector=collector,
                member=member,
                archive_name=archive_name,
                digest_transforms=digest_transforms,
            )
        except BaseException:
            # The build can raise (a digest diagnostic under a RAISE policy), and
            # ``IOBase.__del__`` still calls ``close()``, which needs the verifier.
            # Close the inner this wrapper owns and mark it closed, so the finalizer
            # has nothing left to do.
            try:
                inner.close()
            except Exception:  # noqa: BLE001, S110 - the refusal below is the error to report
                pass
            finally:
                super().close()
            raise

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        # The verifier answers some reads without the inner (``read(0)``, past the
        # end), so the closed check is here, not left to the inner.
        self._checkClosed()
        try:
            return self._verifier.read(self._inner, n)
        except CorruptionError:
            retire_decoder_children(self._inner)
            raise

    @override
    def readall(self) -> bytes:
        # One whole-stream read, as ``ArchiveStreamImpl.readall``: the inherited loop
        # of bounded reads drops the chunks it took when a later one raises, so a
        # retry would start past bytes nobody returned.
        return self.read(-1)

    @override
    def seekable(self) -> bool:
        return is_seekable(self._inner)

    @override
    def seek(self, offset: int, whence: int = 0, /) -> int:
        self._checkClosed()
        if not self.seekable():
            # Before the verifier plans the seek: a forward seek over an inner with a
            # resume point is otherwise only recorded, and would be accepted.
            raise io.UnsupportedOperation("seek on a stream that cannot seek")
        return self._verifier.seek(self._inner, offset, whence)

    def decode_to(self, target: int) -> int:
        self._checkClosed()
        return self._verifier.decode_to(self._inner, target)

    def _digest_intact(self) -> bool | None:
        return self._verifier.digest_intact

    def return_failed_chunks(self) -> None:
        """Set :attr:`MemberVerifier.returns_failed_chunk`, for a handle above that has
        no verifier of its own (``MemberStreamParts.return_failed``)."""
        self._verifier.returns_failed_chunk = True

    def _verification_proofs(self) -> VerificationProofs:
        return self._verifier.proofs().combine(ask_verification_proofs(self._inner))

    @override
    def tell(self) -> int:
        self._checkClosed()
        return self._verifier.tell(self._inner)

    def nearest_resume_offset(self, target: int) -> int | None:
        # Length backstop around a codec stream; preserve the inner's offset space.
        return ask_resume_offset(self._inner, target)

    @override
    def close(self) -> None:
        if self.closed:
            return
        try:
            self._verifier.finish_on_close(self._inner)
        finally:
            # finish_on_close closes the inner; always mark the wrapper closed even
            # when a teardown error from inner.close() propagates.
            if not self.closed:
                super().close()
