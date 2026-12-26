"""ZIP encryption: which members are encrypted, and how a password is chosen.

- Which scheme a member uses and whether its two headers agree on it
  (:func:`_is_encrypted_entry`, :func:`encryption_differences`,
  :func:`_uses_strong_encryption`).
- The cheap key checks' inputs (:func:`_zipcrypto_check_byte`) and the CRC-32 a
  candidate is anchored on (:func:`_member_crc_anchor`).
- The password ladder's plans and verdicts (:class:`_ZipCipher`,
  :func:`_password_confirm_plans`, :class:`_CandidateFailures`,
  :func:`_is_candidate_integrity_failure`), and the stream that reports a lone
  ZipCrypto password's failure as the ambiguity it is
  (:class:`_UnconfirmedZipCryptoStream`).

Both readers use them: ``zip.reader`` from a file and ``zip.forward_reader`` from a
pipe.
"""

from __future__ import annotations

import io
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, BinaryIO, NoReturn

from archivey.exceptions import (
    ArchiveyError,
    CorruptionError,
    EncryptionError,
    ResourceLimitError,
    ResourceUnavailableError,
    TruncatedError,
    raw_message_of,
)
from archivey.internal import kernels
from archivey.internal.backends.zip.aes import WinZipAesInfo, aes_record_differences
from archivey.internal.backends.zip.extras import (
    _ZIP_EXTRA_STRONG_ENCRYPTION,
    iter_extra_fields,
)
from archivey.internal.backends.zip.methods import (
    _WINZIP_AES_METHOD,
    _ZIP_MASK_ENCRYPTED,
    _ZIP_MASK_STRONG_ENCRYPTION,
    _ZIP_MASK_USE_DATA_DESCRIPTOR,
    _ZIP_METHOD_CODECS,
)
from archivey.internal.overrides import override
from archivey.internal.password import unverified_data_error
from archivey.internal.password_confirm import (
    PASSWORD_CONFIRM_PREFIX_BYTES,
    REJECTING_CODECS,
    PasswordConfirmPlan,
    PasswordConfirmVerdict,
    plan_password_confirm,
    run_password_confirm_plan,
)
from archivey.internal.streams.codecs import Codec
from archivey.internal.streams.resume import ask_resume_offset
from archivey.internal.streams.streamtools import DelegatingStream
from archivey.internal.streams.streamtools.binaryio import decode_to, readinto_via_read
from archivey.internal.streams.verify import ask_digest_intact
from archivey.types import ArchiveMember, HashAlgorithm

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

    from archivey.internal.backends.zip.reader import _ZipLocator


_STRONG_ENCRYPTION_MSG = (
    "PKWARE Strong Encryption is not supported (only ZipCrypto and WinZip AES are)"
)


# A password candidate that passed the header check but then failed the member's own
# checks; shared by the compressed and the STORED confirmation paths.
_CANDIDATE_FAILED_MSG = (
    "Password candidate failed integrity validation for this ZIP member"
)


class _CandidateFailures:
    """What the candidates of one confirm run failed with, for the error raised when
    none wins (``ZipReader._finish_password_attempt``).

    ``ambiguous`` holds the one failure to report, ``limits`` the first decoder limit a
    ZipCrypto candidate's decrypted codec settings tripped.
    """

    def __init__(self) -> None:
        self.ambiguous: list[EncryptionError] = []
        self.limits: list[ResourceLimitError] = []

    def failed(self, cause: Exception | None) -> EncryptionError:
        """The error that rejects one candidate whose data failed its checks."""
        failure = EncryptionError(_CANDIDATE_FAILED_MSG)
        if cause is not None:
            failure.__cause__ = cause
        if not self.ambiguous:
            self.ambiguous.append(failure)
        elif isinstance(cause, TruncatedError) and not isinstance(
            self.ambiguous[0].__cause__, TruncatedError
        ):
            # Prefer a truncation any candidate met over the first failure, so the
            # verdict does not follow key order. For a STORED member the length is
            # the ciphertext's and settles it; for a compressed one the decoded
            # length depends on the key, so this is a heuristic there.
            self.ambiguous[0] = failure
        return failure

    def limit_failed(self, exc: ResourceLimitError) -> EncryptionError:
        """The error that rejects a ZipCrypto candidate whose decrypted codec settings
        are over a decoder limit: it may be a wrong key that passed the check byte."""
        if not self.limits:
            self.limits.append(exc)
        failure = EncryptionError(
            "Password candidate decrypted codec settings over a decoder limit for "
            "this ZIP member"
        )
        failure.__cause__ = exc
        return failure


# Methods whose decoder rejects random input (the confirm ladder's codec rung, for
# ZipCrypto and WinZip AES alike): a wrong key dies inside the plaintext prefix, so
# confirmation stops there rather than walk a large member to its CRC or HMAC. Derived
# from REJECTING_CODECS, which the tests re-measure; STORED and PPMd are not in it and
# walk to the CRC or HMAC. The compressed-input half of the budget needs no cap of its
# own here: DEFLATE, Deflate64, LZMA and Zstandard are stream codecs, and bzip2
# produces output after one block, whose compressed size its format bounds.
_ZIP_REJECTING_METHODS = frozenset(
    method for method, codec in _ZIP_METHOD_CODECS.items() if codec in REJECTING_CODECS
)


def _is_candidate_integrity_failure(
    exc: BaseException, *, payload_complete: Callable[[], bool]
) -> bool:
    """Whether ``exc`` can be caused by a wrong key that passed the cheap check.

    A wrong key decrypts to garbage, which the codec rejects or the CRC check at EOF
    catches (``CorruptionError``). A decoder that runs out of garbage before the
    declared size says ``TruncatedError`` too, so that counts when the member's whole
    payload is in the file (``payload_complete()``, asked only then: it costs a seek);
    otherwise the file really is short. The local header is not encrypted, so a damaged
    one is never the key's doing: it raises before decryption starts. Nor is a panic in
    archivey-speedups' ZipCrypto kernel: every byte string is valid input to the cipher,
    so the panic is a kernel bug, and it stays a ``CorruptionError`` that names the
    kernel.
    """
    if kernels.caused_by_panic(exc):
        return False
    # TruncatedError is a CorruptionError subclass, so it must be tested first.
    if isinstance(exc, TruncatedError):
        return payload_complete()
    return isinstance(exc, CorruptionError)


#: A lone ZipCrypto password passed the one-byte check, and the data then failed its
#: integrity check. Either the password is wrong (one in 256 wrong ones pass that byte)
#: or the member is damaged; nothing in the archive can tell the two apart.
_UNCONFIRMED_PASSWORD_FAILURE = (
    "The data failed its integrity check with this password; the password may be "
    "wrong (ZipCrypto checks only one byte of it before decrypting), or the encrypted "
    "member may be corrupt"
)


#: ZIP methods whose codec settings sit inside the member's data: the LZMA properties
#: (method 14) and the PPMd order and memory (method 98). Under ZipCrypto they are
#: encrypted, so a wrong password that passes the one-byte check decrypts them to
#: garbage, and a garbage dictionary or memory size trips ``max_decoder_memory``.
_ZIP_KEYED_SETTINGS_METHODS = frozenset({14, 98})


_UNCONFIRMED_RESOURCE_LIMIT_NOTE = (
    "Under ZipCrypto the password may be wrong: it checks only one byte of the "
    "password before decrypting, and these codec settings are part of the encrypted "
    "data, so a wrong password decrypts them to an arbitrary size."
)


def _unconfirmed_resource_limit(error: ResourceLimitError) -> ResourceLimitError:
    """``error``, from codec settings an unconfirmed ZipCrypto key decrypted, with a note.

    Still a ``ResourceLimitError``: when the size is real (the password was right), a
    caller who raises ``DecoderLimits.max_decoder_memory`` gets a working read.
    """
    return ResourceLimitError(
        f"{raw_message_of(error)} {_UNCONFIRMED_RESOURCE_LIMIT_NOTE}"
    )


@dataclass(frozen=True)
class _ZipCipher:
    """An encrypted member's scheme, and the method and codec its plaintext uses.

    ZipCrypto (``is_aes`` False): a one-byte key check, no MAC, and a stage that seeks
    only by decrypting again from the start. WinZip AES: a two-byte key check and an
    HMAC over the whole ciphertext, which survives seeks.
    """

    stage: Callable[[bytes], BinaryIO]
    method: int
    codec: Codec
    #: The CRC-32 a candidate's plaintext must match: the member's CRC-32 digest
    #: (:func:`_member_crc_anchor`). ``None`` when the member has none, as for AE-2
    #: (the HMAC is its check) and a directory whose CRC field is 0.
    crc_anchor: int | None
    is_aes: bool

    @property
    def keyed_settings(self) -> bool:
        """Whether a wrong key can decrypt the codec settings to an arbitrary size."""
        return not self.is_aes and self.method in _ZIP_KEYED_SETTINGS_METHODS


def _password_confirm_plans(
    size: int, *, method: int, crc_anchor: int | None, is_aes: bool
) -> tuple[PasswordConfirmPlan, bool, PasswordConfirmPlan | None]:
    """How each password candidate is tested, from a file
    (``ZipReader._open_encrypted_confirmed``) and from a pipe
    (``_PassData._judge_sized``).

    Returns ``(per_candidate, reads_to_hmac, full)`` for a member of plaintext
    ``size`` whose plaintext uses ``method``, anchored on ``crc_anchor``
    (:func:`_member_crc_anchor`), under WinZip AES when ``is_aes``:

    - ``per_candidate`` runs for every candidate. It reads at most the prefix budget
      when the member fits in it (the CRC-32 decides) or its codec rejects garbage
      (the codec decides). Otherwise it walks to the member's end, to the CRC-32 or,
      for WinZip AES, to the HMAC, and ``full`` is then ``None``.
    - ``reads_to_hmac`` says that a WinZip AES ``per_candidate`` plan reads to the
      end of the data, where the HMAC is checked.
    - ``full`` is the walk to the member's end: its CRC, or for WinZip AES the HMAC.
      It runs for each candidate that passed ``per_candidate`` when several did,
      since only the end can tell them apart. ``None`` when ``per_candidate``
      already confirms, or the end has nothing to check. A read from a pipe sees the
      data once and never runs it.
    """
    codec_rejects = method in _ZIP_REJECTING_METHODS
    # One substream, the member itself: its CRC is the anchor when the member fits
    # the prefix, and codec rejection decides a larger one.
    plan = plan_password_confirm(
        [(size, crc_anchor)],
        None,
        budget=PASSWORD_CONFIRM_PREFIX_BYTES,
        codec_rejects=codec_rejects,
    )
    # WinZip AES authenticates the whole ciphertext, so reading a member to its end
    # confirms the password (an 80-bit HMAC) whether or not it has a CRC. Take that
    # walk wherever a CRC walk would be taken: the member fits the budget, or its
    # codec cannot reject a wrong key on its own.
    reads_to_hmac = (
        is_aes
        and not plan.confirms
        and (size <= PASSWORD_CONFIRM_PREFIX_BYTES or not codec_rejects)
    )
    if reads_to_hmac:
        plan = PasswordConfirmPlan(
            ((size, crc_anchor),),
            None,
            confirms=True,
            bounded=size <= PASSWORD_CONFIRM_PREFIX_BYTES,
        )
    full_plan: PasswordConfirmPlan | None = None
    if (
        not plan.confirms
        and size > PASSWORD_CONFIRM_PREFIX_BYTES
        and (crc_anchor is not None or is_aes)
    ):
        full_plan = PasswordConfirmPlan(
            ((size, crc_anchor),), None, confirms=True, bounded=False
        )
    return plan, reads_to_hmac, full_plan


def _judge_by_plan(
    decoded: BinaryIO,
    plan: PasswordConfirmPlan,
    *,
    to_hmac: bool,
    input_exhausted: Callable[[], bool] | None = None,
) -> PasswordConfirmVerdict:
    """Run ``plan`` over a candidate's ``decoded`` data (:func:`_password_confirm_plans`).

    ``to_hmac``: the plan reads a WinZip AES member to its end, and a confirmed plan
    then reads once more, because the read that finds the end is the one that checks
    the HMAC (a mismatch raises from it). Data past the declared size rejects the
    candidate. ``input_exhausted`` is passed on (a pipe's kept bytes ran out).

    A plan for an empty member reads nothing, so no decoder would run and every
    candidate past the cheap check would look alike. It reads once here too: an
    empty member can still hold a codec's empty stream (minizip writes an empty file
    as one), which a wrong key decrypts to garbage that the codec refuses or decodes
    to bytes.
    """
    verdict = run_password_confirm_plan(decoded, plan, input_exhausted=input_exhausted)
    reads_end = (to_hmac and verdict is PasswordConfirmVerdict.CONFIRMED) or (
        not plan.read_bytes and verdict is not PasswordConfirmVerdict.REJECTED
    )
    if reads_end and decoded.read(1):
        return PasswordConfirmVerdict.REJECTED
    return verdict


def _try_candidate(
    body: BinaryIO,
    *,
    decode: Callable[[BinaryIO], BinaryIO],
    track: Callable[[BinaryIO], BinaryIO],
    judge: Callable[[BinaryIO], PasswordConfirmVerdict],
    failures: _CandidateFailures,
    keyed_settings: bool,
    is_aes: bool,
    size: int | None,
    payload_complete: Callable[[], bool],
    ran_out: Callable[[], bool] | None = None,
) -> PasswordConfirmVerdict:
    """Judge one password candidate on its decrypt stage ``body``; never ``REJECTED``,
    which raises the error that rejects the candidate instead.

    The trial both readers run: from a file for each candidate
    (``ZipReader._open_encrypted_confirmed``) and from a pipe on the data's kept first
    bytes (``_PassData._probe``). ``decode`` opens the codec over ``body``; ``track``
    wraps the result so a trial decode counts and draws like the caller's stream (the
    measurement counter, the nest's and the listing's decoded caps); ``judge`` reads
    it and gives the verdict.

    A wrong key raises its ``EncryptionError`` from the stage, before ``body`` exists,
    so nothing here mistakes a damaged header for garbage. Then:

    - Codec settings a ZipCrypto key decrypted (``keyed_settings``) that trip a
      decoder limit fail the candidate (:meth:`_CandidateFailures.limit_failed`). A
      shortage (``ResourceUnavailableError``) is not what the settings asked for and
      propagates. The candidate failure ``limit_failed`` builds is an
      ``EncryptionError`` raised in here, and it propagates unchanged, ``ran_out``
      or not.
    - A WinZip AES candidate the plan rejects because its data ended before ``size``
      (``None``: no declared size to hold it to) fails with that ``TruncatedError``
      as its cause, the damage the one-password path reports.
    - An error the key may have caused (:func:`_is_candidate_integrity_failure`)
      fails the candidate; any other propagates. ``ran_out``: damage the decoder
      reports (a ``CorruptionError`` that is not a kernel panic) once the input given
      ran out is not the key's doing, and leaves it ``INCONCLUSIVE``. A limit, an
      unsupported feature or a kernel panic propagates whether or not it ran out.

    Closes what it opened over ``body``, not ``body`` itself.
    """
    probe: BinaryIO | None = None
    decoded: BinaryIO | None = None
    ended_early: TruncatedError | None = None
    try:
        try:
            probe = decode(body)
        except ResourceUnavailableError:
            raise
        except ResourceLimitError as exc:
            if not keyed_settings:
                raise
            raise failures.limit_failed(exc) from exc
        decoded = track(probe)
        verdict = judge(decoded)
        if verdict is PasswordConfirmVerdict.REJECTED and is_aes and size is not None:
            # The plan rejects a short read without saying so. For WinZip AES that is
            # the data ending before its declared size; say so.
            got = probe.tell()
            if got < size and not decoded.read(1):
                ended_early = TruncatedError(
                    f"Decompressed content ended after {got} of {size} expected bytes."
                )
    except EncryptionError:
        # The candidate failure ``limit_failed`` built above. It propagates as is,
        # before the ``ran_out`` rule below could make the candidate INCONCLUSIVE.
        raise
    except ArchiveyError as exc:
        # Running out of the pipe's kept bytes explains only damage the decoder sees,
        # never a limit, an unsupported feature or a kernel panic: those propagate
        # whether or not the kept bytes ran out.
        if (
            ran_out is not None
            and isinstance(exc, CorruptionError)
            and not kernels.caused_by_panic(exc)
            and ran_out()
        ):
            return PasswordConfirmVerdict.INCONCLUSIVE
        if not _is_candidate_integrity_failure(exc, payload_complete=payload_complete):
            raise
        raise failures.failed(exc) from exc
    finally:
        # The trial's decoder, then the codec stream under it.
        if decoded is not None:
            decoded.close()
        if probe is not None:
            probe.close()
    if verdict is PasswordConfirmVerdict.REJECTED:
        raise failures.failed(ended_early)
    return verdict


# The most a move reads at once, as it drops the bytes.
_DECODE_STEP = 1 << 20


class _UnconfirmedZipCryptoStream(DelegatingStream):
    """A ZipCrypto member opened with one password that only its check byte vouched for.

    A wrong password shows up here as a CRC mismatch at the end of the member, or a
    decoder error part way into a compressed one. Both would otherwise read as a
    damaged archive, so they are reported the way the multi-password path reports the
    same ambiguity: as an ``EncryptionError`` that names both causes. The inner stream
    is the decoded member with its CRC verifier, so both arrive as ``ArchiveyError``
    (see :func:`_is_candidate_integrity_failure`).

    ``confirmed_after`` is where the multi-password path's confirm would have stopped
    and accepted the password: :data:`PASSWORD_CONFIRM_PREFIX_BYTES` for a member
    over that size whose codec rejects a wrong key, else ``None`` (only the CRC can
    tell). Once reads from the start have decoded that far without an error, the
    password is as confirmed as that path's, and a later failure raises as it is:
    damage, as for an unencrypted member.
    """

    # Translates errors and changes no byte: the verification level looks through.
    forwards_verification = True

    def __init__(
        self,
        inner: BinaryIO,
        *,
        payload_complete: Callable[[], bool],
        confirmed_after: int | None,
    ) -> None:
        self._payload_complete = payload_complete
        self._confirmed_after = confirmed_after
        self._pos = 0
        # How far reads from the start have decoded with no gap: a seek forward may
        # skip decoding (a seek index), so only bytes a read returned count.
        self._decoded_from_start = 0
        # Bytes a read that crossed the confirm point decoded before a later part of
        # it raised: the next read returns them first. ``_pos`` is past them, the
        # caller is not.
        self._unread = b""
        super().__init__(inner)

    @override
    def tell(self) -> int:
        self._checkClosed()
        if self._unread:
            return self._pos - len(self._unread)
        return super().tell()

    @override
    def read(self, n: int | None = -1, /) -> bytes:
        self._checkClosed()
        if n is None:
            n = -1
        unread = self._unread
        if not unread:
            return self._read(n)
        if 0 <= n <= len(unread):
            self._unread = unread[n:]
            return unread[:n]
        self._unread = b""
        try:
            more = self._read(n - len(unread) if n >= 0 else -1)
        except BaseException:
            self._unread = unread + self._unread
            raise
        return unread + more

    def _read(self, n: int) -> bytes:
        need = self._to_confirm()
        if not need or 0 <= n <= need:
            return self._read_part(n)
        # Decode up to the confirm point on its own, so a failure further on, in the
        # same call, is known to come after it. A part that raises keeps the parts
        # before it for the next read: a read that raises returns nothing.
        parts: list[bytes] = []
        try:
            while need:
                part = self._read_part(need)
                if not part:
                    return b"".join(parts)
                parts.append(part)
                need = self._to_confirm()
            taken = sum(len(part) for part in parts)
            parts.append(self._read_part(n - taken if n >= 0 else -1))
        except BaseException:
            self._unread = b"".join(parts)
            # The frame's own list goes first: the raise's traceback keeps it.
            parts.clear()
            raise
        return b"".join(parts)

    def _read_part(self, n: int) -> bytes:
        try:
            data = super().read(n)
        except Exception as exc:  # noqa: BLE001 - classified, then re-raised
            self._reraise(exc)
        self._advance(len(data))
        return data

    @override
    def readinto(self, b: WriteableBuffer, /) -> int:
        # Overridden too, so the zero-copy passthrough stays on and still translates.
        self._checkClosed()
        if self._unread:
            return readinto_via_read(self, b)
        need = self._to_confirm()
        view = memoryview(b).cast("B")
        try:
            # A short read up to the confirm point, for the reason ``read`` gives.
            got = super().readinto(view[:need] if 0 < need < len(view) else view)
        except Exception as exc:  # noqa: BLE001 - classified, then re-raised
            self._reraise(exc)
        self._advance(got)
        return got

    def _to_confirm(self) -> int:
        """How many more bytes a read from here decodes before the confirm point; 0
        when there is none, it is passed, or the read would not count."""
        if self._confirmed_after is None or self._pos != self._decoded_from_start:
            return 0
        return max(0, self._confirmed_after - self._decoded_from_start)

    @override
    def seek(self, offset: int, whence: int = io.SEEK_SET, /) -> int:
        # A seek of a compressed member decodes nothing until the next read, which the
        # overrides above classify. The seek still raises for a ``SEEK_END`` (finding
        # the size decodes to the end), a seek of a stored member (decryption), and a
        # report the collector escalates.
        self._checkClosed()
        unread = self._unread
        if unread and whence == io.SEEK_CUR:
            # The inner is past the kept bytes, the caller is not.
            offset, whence = self._pos - len(unread) + offset, io.SEEK_SET
        try:
            self._pos = super().seek(offset, whence)
        except Exception as exc:  # noqa: BLE001 - classified, then re-raised
            # The position stays where it was, so the kept bytes stay before it.
            self._reraise(exc)
        self._unread = b""
        return self._pos

    def nearest_resume_offset(self, target: int) -> int | None:
        return ask_resume_offset(self._inner, target)

    def decode_to(self, target: int) -> int:
        """Read forward to ``target`` (``binaryio.decode_to``) and drop the bytes.

        Not the decoder's own move: its bytes would skip the verifier, and only the
        CRC-32 can tell a wrong password that passed the one-byte check.
        """
        self._checkClosed()
        self._unread = b""
        while self._pos < target:
            if not self.read(min(_DECODE_STEP, target - self._pos)):
                # At the end, or where a seek went past it: the decoder says which.
                try:
                    self._pos = decode_to(self._inner, self._pos)
                except Exception as exc:  # noqa: BLE001 - classified, then re-raised
                    self._reraise(exc)
                break
        return self._pos

    def _advance(self, got: int) -> None:
        if self._pos <= self._decoded_from_start:
            self._decoded_from_start = max(self._decoded_from_start, self._pos + got)
        self._pos += got

    def _password_confirmed(self) -> bool:
        return (
            self._confirmed_after is not None
            and self._decoded_from_start >= self._confirmed_after
        )

    def _digest_intact(self) -> bool | None:
        # The password watch above asks after a seek whether the CRC can still run.
        return ask_digest_intact(self._inner)

    def _reraise(self, exc: Exception) -> NoReturn:
        if not self._password_confirmed() and _is_candidate_integrity_failure(
            exc, payload_complete=self._payload_complete
        ):
            raise unverified_data_error(_UNCONFIRMED_PASSWORD_FAILURE) from exc
        raise exc


def _is_encrypted_entry(flags: int, method: int) -> bool:
    """True when the entry's data is encrypted: bit 0, or method 99 (WinZip AES).

    Writers set bit 0 on WinZip AES members too, but method 99 alone means the data
    is encrypted, so listing and opening both ask this one predicate.
    """
    return bool(flags & _ZIP_MASK_ENCRYPTED) or method == _WINZIP_AES_METHOD


def encryption_differences(
    local_flags: int,
    local_method: int,
    local_aes: WinZipAesInfo | None,
    central_flags: int,
    central_method: int,
    central_aes: WinZipAesInfo | None,
) -> list[str]:
    """How a member's local header and central directory entry disagree on its
    encryption: empty when they agree, else one item per difference.

    A file read decrypts by the directory's fields and a read from a pipe by the local
    header's, so any difference means the two would read different data. A file read
    refuses the member (``ZipReader._with_local_method``), and the pass refuses it when
    it gets that far (``_header_disagreements``). The differences: WinZip AES
    (method 99) on one side only, two AES records that differ
    (:func:`aes_record_differences`), and data encrypted on one side only
    (:func:`_is_encrypted_entry`, bit 0 or method 99).
    """
    if (
        local_method == central_method != _WINZIP_AES_METHOD
        and not (local_flags ^ central_flags) & _ZIP_MASK_ENCRYPTED
    ):
        # Nearly every member: one method, not AES, and one encryption bit. Checked
        # first, as every member open asks.
        return []
    differ: list[str] = []
    if local_method != central_method and _WINZIP_AES_METHOD in (
        local_method,
        central_method,
    ):
        differ.append(f"compression method {local_method} against {central_method}")
    elif local_method == central_method == _WINZIP_AES_METHOD:
        differ.extend(aes_record_differences(local_aes, central_aes))
    encrypted = _is_encrypted_entry(local_flags, local_method)
    if encrypted != _is_encrypted_entry(central_flags, central_method):
        differ.append(
            "encrypted in the local header, not in the directory"
            if encrypted
            else "encrypted in the directory, not in the local header"
        )
    return differ


def _uses_strong_encryption(flags: int, extra: bytes) -> bool:
    """True for a PKWARE Strong Encryption member (APPNOTE §7)."""
    # The listing tests this bit before calling, to skip the call.
    if not flags & _ZIP_MASK_ENCRYPTED:
        return False
    if flags & _ZIP_MASK_STRONG_ENCRYPTION:
        return True
    return any(
        field.tag == _ZIP_EXTRA_STRONG_ENCRYPTION for field in iter_extra_fields(extra)
    )


def _member_crc_anchor(member: ArchiveMember) -> int | None:
    """The CRC-32 that tells a right password from a wrong one, or ``None``.

    The member's CRC-32 digest, the one its read is checked against, and not the
    header's CRC field: that field is no digest for an AE-2 member, which stores 0
    by design, nor for a directory whose field is 0 over declared data
    (:func:`_crc_is_digest`). Anchoring on it would reject the right password
    with several candidates where one password reads the member (DR-5).
    """
    digest = member.hashes.get(HashAlgorithm.CRC32)
    return None if digest is None else int.from_bytes(digest, "big")


def _zipcrypto_check_byte(loc: _ZipLocator) -> int:
    """The byte a ZipCrypto header's last plaintext byte must equal.

    The CRC's high byte, or under bit 3 (a data descriptor follows, so the CRC was not
    known when the header was written) the DOS time's.
    """
    if loc.flags & _ZIP_MASK_USE_DATA_DESCRIPTOR:
        return (loc.dos_time >> 8) & 0xFF
    return (loc.crc >> 24) & 0xFF
