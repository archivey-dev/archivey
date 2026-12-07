"""The password state of one RAR reader.

A RAR reader tries the caller's candidates in three places: the header parse, the
program that decodes member data (``unrar`` or ``unar``, which take one password and
cannot try a list), and a RAR5 digest the writer tweaked with the password
(``ConvertHashToMAC``). :class:`RarPasswords` owns what those attempts learn, so each
candidate is judged once per reader: the candidates themselves, the key-derivation
cache, the candidate each RAR5 PswCheck accepted, and the candidate a RAR 3/4 list
resolved to by decoding a member that has no check. Which member stands in for the
archive, and how a RAR 3/4 member is decoded to judge a candidate, stay with the
reader, which passes them in.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from archivey.exceptions import (
    EncryptionError,
    UnsupportedFeatureError,
    raw_message_of,
)
from archivey.internal.backends.rar.crypto import RarKdfCache
from archivey.internal.backends.rar.headers import RarEncryptionInfo
from archivey.internal.backends.rar.rar5 import _check_rar5_password
from archivey.internal.config import KeyDerivationBudget
from archivey.internal.password import (
    _PasswordCandidates,
    _PasswordCandidatesExhausted,
    mark_unverified_data,
    wrong_password_error,
)
from archivey.internal.password_confirm import (
    PasswordConfirmVerdict,
    attempt_with_confirm,
)
from archivey.types import ArchiveFormat, ArchiveMember

_UNDECODABLE_WITH_CANDIDATE = (
    "This RAR member did not decode with the password: it may be wrong, or the "
    "member may be damaged"
)
_UNDECODABLE_WITH_ANY_CANDIDATE = (
    "This RAR member did not decode with any of the passwords: they may all be "
    "wrong, or the member may be damaged"
)

#: One candidate's check: the candidate and the verdict, or an ``EncryptionError``.
PasswordCheck = Callable[[bytes], tuple[bytes, PasswordConfirmVerdict]]


def _password_as_str(password: bytes | str | None) -> str | None:
    if password is None or password == b"" or password == "":
        return None
    if isinstance(password, bytes):
        return password.decode("utf-8", errors="surrogateescape")
    return password


def _undecodable_with_candidate() -> EncryptionError:
    """The failure of a RAR3/4 candidate judged by decoding, which cannot tell why.

    RAR3/4 has no password check, so a wrong key and damage the right key decodes
    into look the same: garbage the decoder refuses, output that ends early, or a CRC
    mismatch. Not marked as a wrong password, so exhaustion does not claim one.
    """
    return EncryptionError(_UNDECODABLE_WITH_CANDIDATE)


class RarPasswords:
    """The candidates of one RAR reader and what trying them has settled."""

    def __init__(
        self,
        candidates: _PasswordCandidates,
        kdf_budget: KeyDerivationBudget,
        archive_name: str | None,
    ) -> None:
        self.candidates = candidates
        self._archive_name = archive_name
        # Every RAR key this reader derives: the header parse, each PswCheck and each
        # tweaked-digest HashKey. An ``-hp`` archive's members repeat the header's
        # salt, so their PswCheck is the header's own derivation.
        self.kdf_cache = RarKdfCache(budget=kdf_budget)
        # The candidate each RAR5 encryption record's PswCheck accepted, keyed by the
        # record's salt, KDF cost and check. RAR writes one salt per archiving run,
        # so this is usually one derivation per archive rather than one per member.
        self._checked: dict[tuple[bytes, int, bytes], bytes] = {}
        # The first member whose PswCheck can judge a candidate, found once on first
        # use (:meth:`check_member`); ``False`` until looked for, ``None`` when there
        # is none.
        self._check_member: ArchiveMember | None | Literal[False] = False
        # Likewise :meth:`reference_member`, with the same sentinel.
        self._reference: ArchiveMember | None | Literal[False] = False
        # The password a RAR3/4 candidate list resolved to, by ``id`` of the member it
        # was judged on (:meth:`judged`), and the members it was confirmed against,
        # whose read then needs no unverified-read report.
        self._judged: dict[int, bytes] = {}
        self._confirmed: set[int] = set()

    def first_candidate_str(self) -> str | None:
        """Password to hand unrar / ConvertHashToMAC, or ``None``.

        Relies on ``_PasswordCandidates.iter_candidates`` yielding
        ``_known_good`` first. After a successful ``attempt()``, that front
        item is the password that worked, not the originally first candidate.
        """
        for password in self.candidates.iter_candidates():
            return _password_as_str(password)
        return None

    def checked(
        self,
        enc: RarEncryptionInfo,
        member: ArchiveMember | None,
        *,
        ask_provider: bool,
    ) -> bytes | None:
        """The candidate ``enc``'s PswCheck accepts, found by trying them in order.

        ``enc`` must pass ``rar.reader._psw_check_usable``. With ``ask_provider``
        this is the ordinary per-unit attempt (known-good, then the list, then the
        provider) and exhaustion raises ``_PasswordCandidatesExhausted``. Without it,
        only the concrete candidates are tried and ``None`` means none matched: a
        caller that must not prompt (building a digest check for a member nobody read
        yet) still gets the right password when the caller listed it, just not first.
        """
        assert enc.check_value is not None
        check_value = enc.check_value
        key = (enc.salt, enc.kdf_count, check_value)
        found = self._checked.get(key)
        if found is not None:
            return found

        def check(password: bytes) -> bytes:
            try:
                _check_rar5_password(
                    check_value,
                    enc.kdf_count,
                    enc.salt,
                    _password_as_str(password) or "",
                    kdf_cache=self.kdf_cache,
                )
            except (EncryptionError, UnicodeError):
                raise wrong_password_error(
                    "Wrong password for this RAR member"
                ) from None
            return password

        if ask_provider:
            found = self.candidates.attempt(member, check)
        else:
            for password in self.candidates.iter_candidates():
                try:
                    found = check(password)
                except EncryptionError:
                    continue
                break
            if found is None:
                return None
        self._checked[key] = found
        return found

    def checked_data_password(
        self, enc: RarEncryptionInfo, member: ArchiveMember
    ) -> str | None:
        """The candidate ``enc``'s PswCheck accepts for ``member``'s data, as text.

        ``None`` when the caller gave none: ``unrar`` then reports the missing
        password itself. Exhausting the candidates raises ``EncryptionError``.
        """
        if not self.candidates.has_passwords():
            # Nothing to try: unrar reports the missing password itself, as before.
            return None
        try:
            found = self.checked(enc, member, ask_provider=True)
        except _PasswordCandidatesExhausted as exc:
            raise EncryptionError(
                raw_message_of(exc),
                archive_name=self._archive_name,
                member_name=member.name,
                source_format=ArchiveFormat.RAR,
            ) from exc
        assert found is not None
        return _password_as_str(found)

    def check_member(
        self, find: Callable[[], ArchiveMember | None]
    ) -> ArchiveMember | None:
        """The first member whose PswCheck can judge a candidate, ``find``-ed once."""
        if self._check_member is False:
            self._check_member = find()
        return self._check_member

    def reference_member(
        self, find: Callable[[], ArchiveMember | None]
    ) -> ArchiveMember | None:
        """The encrypted member a RAR3/4 candidate list is judged on for the archive,
        ``find``-ed once."""
        if self._reference is False:
            self._reference = find()
        return self._reference

    def judged(
        self,
        reference: ArchiveMember,
        make_checks: Callable[
            [], tuple[PasswordCheck, PasswordCheck | None, Callable[[], None]]
        ],
        *,
        for_archive: bool,
    ) -> bytes | None:
        """The candidate that decodes ``reference``, judged once and then kept.

        ``make_checks`` builds the bounded probe, the full check (or ``None``) and the
        cleanup to run once the candidate is chosen (or none was); the reader builds
        them, since they run a program on ``reference``
        (``RarReader._unchecked_password_checks``). The candidates are tried by
        :func:`~archivey.internal.password_confirm.attempt_with_confirm`.

        ``for_archive`` says ``reference`` only stands in for the archive. If its
        checks cannot be built (``UnsupportedFeatureError``: ``unrar`` cannot be
        handed its name), ``None`` is returned then and the list is left unjudged;
        otherwise that error propagates. Exhausting the candidates raises
        ``EncryptionError``, marked as unverified data when every candidate failed to
        decode, since a wrong password and damage look the same.
        """
        found = self._judged.get(id(reference))
        if found is not None:
            return found
        try:
            probe, full_check, cleanup = make_checks()
        except UnsupportedFeatureError:
            if not for_archive:
                raise
            return None
        try:
            found, verdict = attempt_with_confirm(
                self.candidates, reference, probe, full_check
            )
        except _PasswordCandidatesExhausted as exc:
            undecodable = (
                exc.last_error is not None
                and raw_message_of(exc.last_error) == _UNDECODABLE_WITH_CANDIDATE
            )
            error = EncryptionError(
                _UNDECODABLE_WITH_ANY_CANDIDATE if undecodable else raw_message_of(exc),
                archive_name=self._archive_name,
                member_name=reference.name,
                source_format=ArchiveFormat.RAR,
            )
            if undecodable:
                # Wrong password or damage: nothing here can tell which.
                mark_unverified_data(error)
            raise error from exc
        finally:
            cleanup()
        self._judged[id(reference)] = found
        if verdict is PasswordConfirmVerdict.CONFIRMED:
            self._confirmed.add(id(reference))
        return found

    def confirmed(self, member: ArchiveMember) -> bool:
        """Whether :meth:`judged` confirmed its candidate against ``member``'s CRC, so
        a read of it needs no unverified-read report."""
        return id(member) in self._confirmed
